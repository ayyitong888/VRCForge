using System;
using System.Collections.Generic;
using System.Linq;
using static VRCForge.Editor.SkinnedMeshRegionInspection;
using UnityEngine;

namespace VRCForge.Editor
{
    // The Humanoid foot profile uses the mapped foot and toe bones and a contact tolerance.
    internal static class SkinnedMeshFootMeasurement
    {
        internal static object Measure(SkinnedMeshRenderer body, Animator animator, Vector3[] baked, bool left,
            (Vector3 origin, Vector3 normal) plane, string[] shoePaths,
            (SkinnedMeshRenderer renderer, Animator avatar, Vector3[] baked) referencePose,
            SkinnedMeshRegionInspection.SampleMeshes meshes)
        {
            var (origin, normal) = plane;
            var footBone = left ? HumanBodyBones.LeftFoot : HumanBodyBones.RightFoot;
            var toeBone = left ? HumanBodyBones.LeftToes : HumanBodyBones.RightToes;
            var foot = animator.GetBoneTransform(footBone);
            if (foot == null) throw new ArgumentException("The requested Humanoid foot bone is missing.");
            var bodySurface = FootSurface(body, animator, baked, footBone, toeBone);
            var referenceAvatar = referencePose.avatar;
            var referenceToCurrent = referenceAvatar == null ? Quaternion.identity :
                animator.transform.rotation * Quaternion.Inverse(referenceAvatar.transform.rotation);
            Vector3 Aligned(Vector3 point) => referenceAvatar == null ? point :
                animator.transform.position + referenceToCurrent * (point - referenceAvatar.transform.position);
            var referenceSurface = referenceAvatar == null || referencePose.renderer == null || referencePose.baked == null ? null :
                FootSurface(referencePose.renderer, referenceAvatar, referencePose.baked, footBone, toeBone)
                    .ToDictionary(sample => sample.Key, sample => Aligned(sample.Value));
            var axisAvatar = referenceAvatar ?? animator;
            var axisSurface = referenceSurface ?? bodySurface;
            var axisFoot = axisAvatar.GetBoneTransform(footBone);
            var axisToes = axisAvatar.GetBoneTransform(toeBone);
            if (axisFoot == null) throw new ArgumentException("The requested reference Humanoid foot bone is missing.");
            var footOrigin = Aligned(axisFoot.position);
            var footCenter = axisSurface.Count == 0 ? footOrigin :
                axisSurface.Values.Aggregate(Vector3.zero, (sum, point) => sum + point) / axisSurface.Count;
            var direction = Vector3.ProjectOnPlane((axisToes == null ? footCenter : Aligned(axisToes.position)) - footOrigin, normal).normalized;
            var longitudinal = direction == Vector3.zero ? Array.Empty<int>() : axisSurface
                .OrderBy(sample => Vector3.Dot(sample.Value - footOrigin, direction)).Select(sample => sample.Key).ToArray();
            float Height(Vector3 point) => Vector3.Dot(point - origin, normal);
            var samplesPerEnd = (longitudinal.Length + 2) / 3;
            var heel = longitudinal.Take(samplesPerEnd).Where(bodySurface.ContainsKey).ToArray();
            var forefoot = longitudinal.Skip(Math.Max(0, longitudinal.Length - samplesPerEnd)).Where(bodySurface.ContainsKey).ToArray();
            var sole = new List<float>();
            var resolvedShoes = new List<string>();
            var inactiveShoes = new List<string>();
            foreach (var path in shoePaths ?? Array.Empty<string>())
            {
                var target = ResolveExactObject(path);
                var renderers = target.GetComponents<Renderer>();
                if (renderers.Length != 1 || !target.transform.IsChildOf(animator.transform) || renderers[0] == body)
                    throw new ArgumentException($"Each footwear path must identify one separate Renderer below the current Humanoid: '{path}'.");
                var resolvedPath = ComponentCrudCore.GetHierarchyPath(target.transform);
                if (!target.activeInHierarchy || !renderers[0].enabled)
                {
                    inactiveShoes.Add(resolvedPath);
                    continue;
                }
                var mesh = renderers[0] is SkinnedMeshRenderer skinned ? skinned.sharedMesh :
                    renderers[0] is MeshRenderer ? target.GetComponent<MeshFilter>()?.sharedMesh : null;
                if (mesh == null) throw new ArgumentException($"Footwear needs a mesh: '{path}'.");
                var points = renderers[0] is SkinnedMeshRenderer shoe ?
                    SkinnedMeshRegionInspection.BakeVertices(shoe, sample: meshes) : SkinnedMeshRegionInspection.SourceVectors(mesh);
                sole.AddRange(SurfaceVertices(mesh, points, target.transform).Select(sample => Height(sample.point)));
                resolvedShoes.Add(resolvedPath);
            }
            var heelHeights = heel.Select(index => Height(bodySurface[index])).ToArray();
            var forefootHeights = forefoot.Select(index => Height(bodySurface[index])).ToArray();
            return new
            {
                side = left ? "left" : "right",
                referencePlane = new { point = VectorPayload(origin), normal = VectorPayload(normal), contactToleranceMeters = PlaneToleranceMeters },
                longitudinalAxisSource = direction == Vector3.zero ? "unavailable" : axisToes == null ? "foot_surface_centroid" : "toe_bone",
                longitudinalSampleSource = referenceSurface == null ? "current_surface" : "indexed_reference_surface",
                heelSampleCount = heel.Length, forefootSampleCount = forefoot.Length, soleSampleCount = sole.Count,
                heelHeightMeters = Quantile(heelHeights, 0.50f), forefootHeightMeters = Quantile(forefootHeights, 0.50f),
                heelHeightRange = HeightRange(heelHeights),
                forefootHeightRange = HeightRange(forefootHeights),
                soleHeightRange = HeightRange(sole),
                soleLowestPointRelation = sole.Count == 0 ? "unavailable" : PlaneRelation(sole.Min()),
                referenceHeelHeightMeters = referenceSurface == null ? null : Quantile(heel.Select(index => Height(referenceSurface[index])), 0.50f),
                referenceForefootHeightMeters = referenceSurface == null ? null : Quantile(forefoot.Select(index => Height(referenceSurface[index])), 0.50f),
                heelDeltaFromReferenceMeters = referenceSurface == null ? null : Quantile(heel.Select(index => Height(bodySurface[index]) - Height(referenceSurface[index])), 0.50f),
                forefootDeltaFromReferenceMeters = referenceSurface == null ? null : Quantile(forefoot.Select(index => Height(bodySurface[index]) - Height(referenceSurface[index])), 0.50f),
                soleHeightMeters = sole.Count == 0 ? (float?)null : sole.Min(),
                footwearRendererPaths = resolvedShoes.ToArray(),
                inactiveFootwearRendererPaths = inactiveShoes.ToArray(),
                heightScope = "Heel and forefoot samples are the two end thirds along the mapped foot axis. Heights use the supplied world plane normal."
            };
        }

        private static Dictionary<int, Vector3> FootSurface(SkinnedMeshRenderer body, Animator avatar, Vector3[] baked,
            HumanBodyBones footBone, HumanBodyBones toeBone)
        {
            var foot = avatar.GetBoneTransform(footBone);
            var toes = avatar.GetBoneTransform(toeBone);
            var humanoidBones = MappedHumanoidBones(avatar);
            var footBones = new HashSet<Transform>(CollectSegmentBones(foot, humanoidBones));
            foreach (var item in CollectSegmentBones(toes, humanoidBones)) footBones.Add(item);
            var bones = body.bones;
            var weights = SkinnedMeshLayerFit.DominantIndices(body.sharedMesh);
            return SurfaceVertices(body.sharedMesh, baked, body.transform).Where(sample =>
                sample.index < weights.Length && IsFootBone(weights[sample.index], bones, footBones))
                .ToDictionary(sample => sample.index, sample => sample.point);
        }

        private static bool IsFootBone(int index, Transform[] bones, HashSet<Transform> footBones) =>
            index >= 0 && index < bones.Length && bones[index] != null && footBones.Contains(bones[index]);

        internal sealed class PlaneHeightRange
        {
            public float? minimumMeters { get; set; }
            public float? maximumMeters { get; set; }
            public int belowPlaneCount { get; set; }
            public int onPlaneCount { get; set; }
            public int abovePlaneCount { get; set; }
            public string relation { get; set; }
        }

        private const float PlaneToleranceMeters = 0.00005f;

        private static string PlaneRelation(float height) =>
            height < -PlaneToleranceMeters ? "below_plane" : height > PlaneToleranceMeters ? "above_plane" : "on_plane";

        internal static PlaneHeightRange HeightRange(IReadOnlyCollection<float> heights)
        {
            var result = new PlaneHeightRange { relation = "unavailable" };
            if (heights.Count == 0) return result;
            result.minimumMeters = heights.Min();
            result.maximumMeters = heights.Max();
            result.belowPlaneCount = heights.Count(value => value < -PlaneToleranceMeters);
            result.abovePlaneCount = heights.Count(value => value > PlaneToleranceMeters);
            result.onPlaneCount = heights.Count - result.belowPlaneCount - result.abovePlaneCount;
            result.relation = result.belowPlaneCount > 0 && result.abovePlaneCount > 0 ? "straddles_plane" :
                result.belowPlaneCount > 0 ? "below_plane" : result.abovePlaneCount > 0 ? "above_plane" : "on_plane";
            return result;
        }
    }
}
