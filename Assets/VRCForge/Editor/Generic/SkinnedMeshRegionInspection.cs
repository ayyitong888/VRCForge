using System;
using System.Collections.Generic;
using System.Linq;
using Unity.Collections;
using UnityEditor;
using Newtonsoft.Json.Linq;
using UnityEngine;
using UnityEngine.Rendering;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    internal static class SkinnedMeshRegionInspection
    {
        private const float CollapsedRadiusRatio = 0.15f;
        private const int LocationSampleLimit = 8;

        private static (HumanBodyBones bone, HumanBodyBones end)[] RegionAxes(string region)
        {
            return region switch
            {
                "chest" => new[]
                {
                    (HumanBodyBones.Chest, HumanBodyBones.Neck),
                    (HumanBodyBones.UpperChest, HumanBodyBones.Neck),
                    (HumanBodyBones.Spine, HumanBodyBones.Chest)
                },
                "upper_torso" => new[] { (HumanBodyBones.Spine, HumanBodyBones.Chest) },
                "waist_hip" => new[] { (HumanBodyBones.Hips, HumanBodyBones.Spine) },
                "upper_arm_left" => new[] { (HumanBodyBones.LeftUpperArm, HumanBodyBones.LeftLowerArm) },
                "upper_arm_right" => new[] { (HumanBodyBones.RightUpperArm, HumanBodyBones.RightLowerArm) },
                "forearm_left" => new[] { (HumanBodyBones.LeftLowerArm, HumanBodyBones.LeftHand) },
                "forearm_right" => new[] { (HumanBodyBones.RightLowerArm, HumanBodyBones.RightHand) },
                "hand_left" => new[] { (HumanBodyBones.LeftHand, HumanBodyBones.LeftMiddleProximal) },
                "hand_right" => new[] { (HumanBodyBones.RightHand, HumanBodyBones.RightMiddleProximal) },
                "thigh_left" => new[] { (HumanBodyBones.LeftUpperLeg, HumanBodyBones.LeftLowerLeg) },
                "thigh_right" => new[] { (HumanBodyBones.RightUpperLeg, HumanBodyBones.RightLowerLeg) },
                "calf_left" => new[] { (HumanBodyBones.LeftLowerLeg, HumanBodyBones.LeftFoot) },
                "calf_right" => new[] { (HumanBodyBones.RightLowerLeg, HumanBodyBones.RightFoot) },
                "foot_left" => new[] { (HumanBodyBones.LeftFoot, HumanBodyBones.LeftToes) },
                "foot_right" => new[] { (HumanBodyBones.RightFoot, HumanBodyBones.RightToes) },
                _ => throw new ArgumentException($"Unsupported boneRegion '{region}'.")
            };
        }

        private static bool Finite(float value) => !float.IsNaN(value) && !float.IsInfinity(value);

        private static bool Finite(Vector3 value) => Finite(value.x) && Finite(value.y) && Finite(value.z);

        private static object VectorPayload(Vector3 value) => new { x = value.x, y = value.y, z = value.z };

        private static object BoundsPayload(Bounds bounds) => new
        {
            min = VectorPayload(bounds.min), max = VectorPayload(bounds.max),
            center = VectorPayload(bounds.center), size = VectorPayload(bounds.size)
        };

        private static int DominantBone(BoneWeight weight)
        {
            var first = Mathf.Max(weight.weight0, weight.weight1);
            var second = Mathf.Max(weight.weight2, weight.weight3);
            if (Mathf.Max(first, second) <= 0f) return -1;
            if (first >= second) return weight.weight0 >= weight.weight1 ? weight.boneIndex0 : weight.boneIndex1;
            return weight.weight2 >= weight.weight3 ? weight.boneIndex2 : weight.boneIndex3;
        }

        internal static VRCForgeToolResult AlignmentFailure(Mesh source, Vector3[] rest, Vector3[] baked, int boneWeightCount)
        {
            var sharedVertexCount = source.vertexCount;
            var restVertexCount = rest?.Length ?? 0;
            var bakedVertexCount = baked?.Length ?? 0;
            if (sharedVertexCount > 0 && sharedVertexCount == restVertexCount &&
                sharedVertexCount == bakedVertexCount && sharedVertexCount == boneWeightCount)
                return null;

            var reason = boneWeightCount == 0 ? "missing_bone_weights" : "vertex_count_mismatch";
            return VRCForgeToolResult.FailedWithCode("skinned_mesh_vertex_alignment_invalid",
                $"Cannot measure '{source.name}': {reason} (shared={sharedVertexCount}, rest={restVertexCount}, baked={bakedVertexCount}, weights={boneWeightCount}).",
                new { reason, sharedVertexCount, restVertexCount, bakedVertexCount, boneWeightCount });
        }

        // A nested bake must abort the whole measurement, including any earlier layer findings.
        internal sealed class VertexAlignmentException : InvalidOperationException
        {
            internal VRCForgeToolResult Failure { get; }
            internal VertexAlignmentException(VRCForgeToolResult failure) : base(failure.Message) => Failure = failure;
        }

        // Created for one synchronous sample only. Never share evaluated vertices between Unity frames.
        internal sealed class SampleMeshes
        {
            private readonly Dictionary<SkinnedMeshRenderer, (Vector3[] vertices, Vector3[] normals)> results =
                new Dictionary<SkinnedMeshRenderer, (Vector3[], Vector3[])>();
            private readonly Dictionary<Mesh, Vector3[]> rest = new Dictionary<Mesh, Vector3[]>();
            internal int BakeCount { get; private set; }
            internal Vector3[] Rest(Mesh source) =>
                rest.TryGetValue(source, out var vertices) ? vertices : rest[source] = SourceVectors(source);

            internal (Vector3[] vertices, Vector3[] normals) Read(SkinnedMeshRenderer renderer)
            {
                if (results.TryGetValue(renderer, out var geometry)) return geometry;
                var mesh = new Mesh();
                try
                {
                    BakeCount++;
                    renderer.BakeMesh(mesh, false);
                    return results[renderer] = (mesh.vertices, mesh.normals);
                }
                finally { UnityEngine.Object.DestroyImmediate(mesh); }
            }
        }

        internal static VRCForgeToolResult Measure(SkinnedMeshRenderer renderer, int componentIndex,
            InspectSkinnedMeshDeformationTool.InspectSkinnedMeshDeformationParameters options, Vector3[] rest,
            Vector3[] baked, Vector3[] bakedNormals, SampleMeshes sample = null)
        {
            var weights = renderer.sharedMesh.boneWeights;
            var failure = AlignmentFailure(renderer.sharedMesh, rest, baked, weights.Length);
            if (failure != null) return failure;
            var region = options.boneRegion.Trim();
            var axes = RegionAxes(region);
            var animator = renderer.GetComponentInParent<Animator>(true);
            if (animator == null || !animator.isHuman)
                return VRCForgeToolResult.Failed("boneRegion requires a Humanoid Animator above the SkinnedMeshRenderer.");
            var limbBones = options.clothingRendererPaths == null ? null : LimbSegmentBones(animator, axes[0].bone);
            var excluded = sample != null && limbBones != null ? new JArray() : null;
            var limbCovers = options.clothingRendererPaths == null ? null
                : FindLimbCoveringClothing(renderer, animator, limbBones, options.clothingRendererPaths, excluded);
            var fitVertices = limbCovers?.Length > 0 ? new List<int>() : null;
            var restRadii = fitVertices != null ? new List<float>() : null;
            var shoePaths = options.footwearRendererPaths ?? Array.Empty<string>();
            var footRegion = region == "foot_left" || region == "foot_right";
            var chestNames = options.chestBlendshapeNames ?? Array.Empty<string>();
            var exclusiveNames = options.exclusiveChestBlendshapeNames ?? Array.Empty<string>();
            if ((chestNames.Length != 0 || exclusiveNames.Length != 0) &&
                (region != "chest" || chestNames.Length == 0 || string.IsNullOrWhiteSpace(options.referenceGameObjectPath)))
                throw new ArgumentException("Chest geometry requires boneRegion chest, exact chestBlendshapeNames and a referenceGameObjectPath.");
            if (!footRegion && (options.referencePlane != null || shoePaths.Length != 0))
                throw new ArgumentException("referencePlane and footwearRendererPaths require a foot region.");
            if (shoePaths.Length != 0 && options.referencePlane == null)
                throw new ArgumentException("footwearRendererPaths requires an explicit referencePlane.");

            var bones = renderer.bones;
            var poses = renderer.sharedMesh.bindposes;
            var toLocal = renderer.transform.worldToLocalMatrix;
            var humanoidBones = MappedHumanoidBones(animator);
            var primaryFrames = new Dictionary<int, (Vector3 restCenter, Vector3 restAxis, Vector3 bakedCenter, Vector3 bakedAxis)>();
            var auxiliaryFrames = new Dictionary<int, (Vector3 restCenter, Vector3 restAxis, Vector3 bakedCenter, Vector3 bakedAxis)>();
            var auxiliaryBoneIndices = new HashSet<int>();
            var boneNames = new Dictionary<int, string>();
            foreach (var (human, end) in axes)
            {
                var bone = animator.GetBoneTransform(human);
                if (bone == null) continue;
                var next = animator.GetBoneTransform(end) ?? bone.parent;
                if (next == null) continue;
                var boneIndex = Array.IndexOf(bones, bone);
                var nextIndex = Array.IndexOf(bones, next);
                var bakedCenter = toLocal.MultiplyPoint3x4(bone.position);
                var bakedAxis = toLocal.MultiplyVector(next.position - bone.position).normalized;
                var segmentBones = CollectSegmentBones(bone, humanoidBones);
                for (var index = 0; index < bones.Length && index < poses.Length; index++)
                {
                    var candidate = bones[index];
                    if (candidate == null || !segmentBones.Contains(candidate)) continue;
                    if (candidate == bone)
                    {
                        if (primaryFrames.ContainsKey(index)) continue;
                        var bindToRest = poses[index].inverse;
                        var center = bindToRest.MultiplyPoint3x4(Vector3.zero);
                        var axis = nextIndex >= 0 && nextIndex < poses.Length
                            ? poses[nextIndex].inverse.MultiplyPoint3x4(Vector3.zero) - center
                            : bindToRest.MultiplyVector(bone.InverseTransformPoint(next.position));
                        primaryFrames[index] = (center, axis.normalized, bakedCenter, bakedAxis);
                        boneNames[index] = candidate.name;
                    }
                    else if (!primaryFrames.ContainsKey(index) && !auxiliaryFrames.ContainsKey(index))
                    {
                        Vector3 center;
                        Vector3 axis;
                        if (boneIndex >= 0 && boneIndex < poses.Length)
                        {
                            var parentBindToRest = poses[boneIndex].inverse;
                            center = parentBindToRest.MultiplyPoint3x4(Vector3.zero);
                            axis = nextIndex >= 0 && nextIndex < poses.Length
                                ? poses[nextIndex].inverse.MultiplyPoint3x4(Vector3.zero) - center
                                : parentBindToRest.MultiplyVector(bone.InverseTransformPoint(next.position));
                        }
                        else
                        {
                            var auxBindToRest = poses[index].inverse;
                            center = auxBindToRest.MultiplyPoint3x4(candidate.InverseTransformPoint(bone.position));
                            var endPoint = auxBindToRest.MultiplyPoint3x4(candidate.InverseTransformPoint(next.position));
                            axis = endPoint - center;
                            if (axis.sqrMagnitude <= 1e-12f)
                            {
                                axis = auxBindToRest.MultiplyVector(candidate.InverseTransformDirection(next.position - bone.position));
                            }
                        }
                        auxiliaryFrames[index] = (center, axis.normalized, bakedCenter, bakedAxis);
                        auxiliaryBoneIndices.Add(index);
                        boneNames[index] = candidate.name;
                    }
                }
            }

            var hasPrimaryDominantVertex = options.clothingRendererPaths != null && Enumerable.Range(0, rest.Length)
                .Any(i => primaryFrames.ContainsKey(DominantBone(weights[i])));
            var frames = new Dictionary<int, (Vector3 restCenter, Vector3 restAxis, Vector3 bakedCenter, Vector3 bakedAxis)>(primaryFrames);
            if (!hasPrimaryDominantVertex)
            {
                foreach (var pair in auxiliaryFrames)
                {
                    if (!frames.ContainsKey(pair.Key))
                    {
                        frames[pair.Key] = pair.Value;
                    }
                }
            }

            // Mesh.vertices retains unused importer/build vertices. Only indexed triangles provide a surface.
            var covered = TriangleVertexCoverage(renderer.sharedMesh);
            var scope = axes.SelectMany(axis => new[] { axis.bone, axis.end }).Distinct().ToArray();
            var regionMask = RegionScopeMask(renderer, animator, axes, humanoidBones);
            var topologyVertexCount = regionMask.Count(inScope => inScope);
            var orphanedVertices = Enumerable.Range(0, covered.Length).Where(index => regionMask[index] && !covered[index]);
            var orphans = orphanedVertices.Count();
            var selected = new List<int>();
            var matchedBones = new HashSet<string>(StringComparer.Ordinal);
            var matchedAuxiliaryBones = new HashSet<string>(StringComparer.Ordinal);
            var restFinite = 0;
            var bakedFinite = 0;
            var surfaceFinite = 0;
            var measured = 0;
            var collapsed = 0;
            var collapsedVertices = new List<int>(LocationSampleLimit);
            var restBounds = new Bounds();
            var bakedBounds = new Bounds();
            // A clothing request addresses one limb axis. Auxiliary skin bones
            // share that axis for the fit mask without redefining the structural measurements.
            var fitFrame = fitVertices == null ? default : frames.Values.FirstOrDefault();
            for (var i = 0; i < rest.Length; i++)
            {
                var dominant = DominantBone(weights[i]);
                var structural = frames.TryGetValue(dominant, out var frame);
                if (!structural)
                {
                    if (fitVertices == null || dominant < 0 || dominant >= bones.Length || !limbBones.Contains(bones[dominant]))
                        continue;
                    frame = fitFrame;
                }
                var haveBaked = Finite(baked[i]);
                if (structural)
                {
                    selected.Add(i);
                    if (boneNames.TryGetValue(dominant, out var boneName))
                    {
                        matchedBones.Add(boneName);
                        if (auxiliaryBoneIndices.Contains(dominant)) matchedAuxiliaryBones.Add(boneName);
                    }
                    if (haveBaked) bakedFinite++;
                }
                if (!covered[i]) continue;
                var haveRest = Finite(rest[i]);
                if (structural && haveRest)
                {
                    if (restFinite++ == 0) restBounds = new Bounds(rest[i], Vector3.zero);
                    else restBounds.Encapsulate(rest[i]);
                }
                if (structural && haveBaked)
                {
                    if (surfaceFinite++ == 0) bakedBounds = new Bounds(baked[i], Vector3.zero);
                    else bakedBounds.Encapsulate(baked[i]);
                }
                if (!haveRest || !haveBaked || frame.restAxis == Vector3.zero || frame.bakedAxis == Vector3.zero) continue;
                var restRadius = Vector3.Cross(rest[i] - frame.restCenter, frame.restAxis).magnitude;
                if (restRadius <= 0.00001f) continue;
                var bakedRadius = Vector3.Cross(baked[i] - frame.bakedCenter, frame.bakedAxis).magnitude;
                var isCollapsed = bakedRadius < restRadius * CollapsedRadiusRatio;
                if (structural)
                {
                    measured++;
                    if (isCollapsed)
                    {
                        collapsed++;
                        if (collapsedVertices.Count < LocationSampleLimit) collapsedVertices.Add(i);
                    }
                    if (restRadii != null)
                    {
                        var toWorld = renderer.localToWorldMatrix;
                        var worldAxis = toWorld.MultiplyVector(frame.restAxis).normalized;
                        var worldRadius = Vector3.Cross(toWorld.MultiplyVector(rest[i] - frame.restCenter), worldAxis).magnitude;
                        if (Finite(worldRadius) && worldRadius > 0f) restRadii.Add(worldRadius);
                    }
                }
                if (!isCollapsed) fitVertices?.Add(i);
            }

            (SkinnedMeshRenderer renderer, Animator avatar, Vector3[] baked) referencePose = default;
            var reference = string.IsNullOrWhiteSpace(options.referenceGameObjectPath) ? null : CompareReference(
                renderer, animator, axes, componentIndex, options.referenceGameObjectPath, rest, baked,
                selected, regionMask, covered, out referencePose, sample);
            if (selected.Count == 0 && reference == null)
                return VRCForgeToolResult.Failed($"No vertices have dominant weights in boneRegion '{region}'.");

            var chest = chestNames.Length == 0 ? null : SkinnedMeshChestMeasurement.Measure(renderer, animator, baked,
                referencePose.renderer, referencePose.avatar, referencePose.baked, chestNames, exclusiveNames, options.measureChestShape, sample);
            var findings = new List<object>(CoverageFindings(measured, reference?.comparisonStatus));
            var abnormalOrphans = reference?.newlyOrphanedVertexCount ?? orphans;
            if (abnormalOrphans > 0)
            {
                var locations = reference?.newlyOrphanedLocations ?? SampleWorldVertices(renderer, baked, orphanedVertices);
                findings.Add(new { code = "regional_vertices_orphaned", severity = "abnormal", orphanedVertexCount = abnormalOrphans,
                    locations, locationCoverageComplete = locations.Length == abnormalOrphans });
            }
            if (chest?.coActive == true)
                findings.Add(new { code = "mutually_exclusive_blendshapes_active", severity = "abnormal",
                    chest.exclusiveBlendshapeNames, chest.activeBlendshapeNames });
            if (collapsed > 0)
            {
                var locations = SampleWorldVertices(renderer, baked, collapsedVertices);
                findings.Add(new { code = "regional_vertices_collapsed", severity = "abnormal", collapsedVertexCount = collapsed,
                    locations, locationCoverageComplete = locations.Length == collapsed });
            }
            if (reference?.removedTriangleCount > 0)
                findings.Add(new { code = "regional_triangles_removed", severity = "abnormal", removedTriangleCount = reference.removedTriangleCount,
                    locations = reference.removedTriangleLocations,
                    locationCoverageComplete = reference.removedTriangleLocations.Length == reference.removedTriangleCount });

            var fitSample = chest?.FitIndices.Length > 0 ? chest.FitIndices :
                footRegion ? Enumerable.Range(0, regionMask.Length).Where(index => regionMask[index] && covered[index]).ToArray() :
                selected.Where(index => covered[index]).ToArray();
            var layerFit = InspectSkinnedMeshDeformationTool.MeasureLayerFit(renderer, options, baked, bakedNormals, fitSample, sample);
            if (fitVertices?.Count > 0)
            {
                var fitScope = new HashSet<int>(fitVertices);
                layerFit = SkinnedMeshLayerFit.Measure(renderer, limbCovers, fitScope.Contains, baked, bakedNormals,
                    compareEachOuterToInner: true, sample: sample);
            }
            var hasLocalAnomaly = collapsed > 0 || abnormalOrphans > 0 || reference?.removedTriangleCount > 0 || chest?.coActive == true;
            var suspectBlendshapes = SkinnedMeshBlendshapeSuspects.Measure(renderer,
                fitSample.Where(index => index < rest.Length && index < baked.Length && Finite(rest[index]) && Finite(baked[index])),
                options.includeSuspectBlendshapes, hasLocalAnomaly);
            object payload = new
            {
                action = "inspect_skinned_mesh_deformation", gameObjectPath = ComponentCrudCore.GetHierarchyPath(renderer.transform),
                avatarPath = ComponentCrudCore.GetHierarchyPath(animator.transform), componentIndex, meshName = renderer.sharedMesh.name,
                boneRegion = region, regionVertexCount = selected.Count, regionMeasuredVertexCount = measured, regionFiniteVertexCount = bakedFinite,
                regionTopologyVertexCount = topologyVertexCount, regionOrphanedVertexCount = orphans,
                regionReferencedFiniteVertexCount = surfaceFinite,
                limbCoveringRendererPaths = limbCovers?.Select(cover => ComponentCrudCore.GetHierarchyPath(cover.transform)).ToArray(),
                limbRestDiameterMm = restRadii == null ? null : LimbRestDiameterMm(restRadii),
                matchedBoneNames = matchedBones.OrderBy(name => name, StringComparer.Ordinal).ToArray(),
                includedAuxiliaryBoneNames = matchedAuxiliaryBones.OrderBy(name => name, StringComparer.Ordinal).ToArray(),
                limbFitSampleScope = fitVertices == null ? null :
                    "Finite, triangle-referenced, non-collapsed vertices dominated by the Humanoid limb bone or its non-Humanoid descendants before the next mapped bone.",
                regionRestAabb = restFinite > 0 ? BoundsPayload(restBounds) : null,
                regionBakedAabb = surfaceFinite > 0 ? BoundsPayload(bakedBounds) : null,
                bakedToRestScaleRatio = surfaceFinite > 0 && restBounds.size.magnitude > 0f
                    ? (float?)(bakedBounds.size.magnitude / restBounds.size.magnitude) : null,
                collapsedVertexRatio = measured > 0 ? (float?)collapsed / measured : null,
                referenceGeometry = reference,
                chestGeometry = chest,
                layerFit,
                footGeometry = options.referencePlane == null ? null : MeasureFoot(
                    renderer, animator, baked, region == "foot_left", options.referencePlane, shoePaths, referencePose, sample),
                geometryFindings = findings.ToArray(),
                outfitsUntouchedNote = "No clothing GameObject activeSelf or renderer visibility was changed.",
                geometryScope = "Current evaluated mesh and pose; unevaluated build-time drivers are not applied by this inspection."
            };
            if (sample != null)
            {
                var measuredRegion = JObject.FromObject(payload);
                if (excluded != null) measuredRegion["excludedClothing"] = excluded;
                var world = renderer.localToWorldMatrix;
                double area = 0;
                int triangles = 0, invalid = 0;
                VisitTriangles(renderer.sharedMesh, (a, b, c) =>
                {
                    if (!regionMask[a] || !regionMask[b] || !regionMask[c]) return;
                    var cross = Vector3.Cross(world.MultiplyVector(baked[b] - baked[a]), world.MultiplyVector(baked[c] - baked[a]));
                    if (!Finite(cross)) { invalid++; return; }
                    area += cross.magnitude * .5;
                    triangles++;
                });
                measuredRegion["surface"] = JObject.FromObject(new { fullyInRegionTriangles = triangles, nonFiniteTriangles = invalid,
                    worldAreaM2 = triangles > 0 ? (double?)area : null });
                payload = measuredRegion;
            }
            if (suspectBlendshapes.Length != 0)
            {
                var enriched = payload as JObject ?? JObject.FromObject(payload);
                enriched["suspectBlendshapes"] = JArray.FromObject(suspectBlendshapes);
                enriched["suspectBlendshapeDisplacementScope"] =
                    "Per-shape vertex deltas at the current weight and reconstructed skin pose, in world meters. RMS includes unchanged vertices in the measured region. This ranks contributions for investigation.";
                payload = enriched;
            }
            return VRCForgeToolResult.Completed("Inspected current baked humanoid-region geometry without changing clothing or assets.", payload);
        }

        private static object[] SampleWorldVertices(SkinnedMeshRenderer renderer, Vector3[] baked, IEnumerable<int> vertices)
        {
            var toWorld = renderer.localToWorldMatrix;
            return vertices.Where(index => index < baked.Length && Finite(baked[index])).Take(LocationSampleLimit)
                .Select(index => (object)new { vertexIndex = index, worldMeters = VectorPayload(toWorld.MultiplyPoint3x4(baked[index])) })
                .ToArray();
        }

        internal static IEnumerable<object> CoverageFindings(int measuredVertexCount, string referenceComparisonStatus)
        {
            if (measuredVertexCount == 0)
                yield return new { code = "regional_surface_unmeasurable", severity = "indeterminate", measuredVertexCount };
            if (referenceComparisonStatus != null && referenceComparisonStatus != "comparable")
                yield return new { code = "regional_reference_incompatible", severity = "indeterminate", referenceComparisonStatus };
        }

        private sealed class ReferenceGeometry
        {
            public string comparisonStatus { get; set; }
            public string referenceGameObjectPath { get; set; }
            public string referenceScenePath { get; set; }
            public int referenceRegionVertexCount { get; set; }
            public int currentRegionVertexCount { get; set; }
            public int referenceTriangleCount { get; set; }
            public int currentTriangleCount { get; set; }
            public int? removedTriangleCount { get; set; }
            public int? addedTriangleCount { get; set; }
            public int referenceOrphanedVertexCount { get; set; }
            public int currentOrphanedVertexCount { get; set; }
            public int? newlyOrphanedVertexCount { get; set; }
            internal object[] newlyOrphanedLocations;
            internal object[] removedTriangleLocations;
            public object displacement { get; set; }
            public string topologyScope { get; set; }
        }

        private static ReferenceGeometry CompareReference(SkinnedMeshRenderer current, Animator currentAvatar,
            (HumanBodyBones bone, HumanBodyBones end)[] axes, int componentIndex, string path, Vector3[] rest, Vector3[] baked, List<int> selected,
            bool[] currentMask, bool[] currentCovered,
            out (SkinnedMeshRenderer renderer, Animator avatar, Vector3[] baked) referencePose, SampleMeshes sample)
        {
            referencePose = default;
            var target = ResolveExactObject(path);
            var reference = ComponentCrudCore.ResolveComponent(target, typeof(SkinnedMeshRenderer), componentIndex) as SkinnedMeshRenderer;
            if (reference == null || reference.sharedMesh == null || reference == current)
                throw new ArgumentException("referenceGameObjectPath must identify a separate SkinnedMeshRenderer with a shared mesh.");
            var referenceAvatar = reference.GetComponentInParent<Animator>(true);
            if (referenceAvatar == null || !referenceAvatar.isHuman)
                throw new ArgumentException("referenceGameObjectPath requires a reference Humanoid Animator.");

            // Include the joint at the far end so seams contributing to this segment stay in scope.
            var referenceMask = RegionScopeMask(reference, referenceAvatar, axes, MappedHumanoidBones(referenceAvatar));
            var referenceCovered = TriangleVertexCoverage(reference.sharedMesh);
            var currentTriangles = RegionTriangles(current.sharedMesh, currentMask);
            var referenceTriangles = RegionTriangles(reference.sharedMesh, referenceMask);
            var result = new ReferenceGeometry
            {
                comparisonStatus = "incompatible_vertex_mapping",
                referenceGameObjectPath = ComponentCrudCore.GetHierarchyPath(reference.transform),
                referenceScenePath = reference.gameObject.scene.path,
                referenceRegionVertexCount = referenceMask.Count(value => value),
                currentRegionVertexCount = currentMask.Count(value => value),
                referenceTriangleCount = referenceTriangles.Values.Sum(),
                currentTriangleCount = currentTriangles.Values.Sum(),
                currentOrphanedVertexCount = Enumerable.Range(0, currentMask.Length)
                    .Count(index => currentMask[index] && !currentCovered[index]),
                referenceOrphanedVertexCount = Enumerable.Range(0, referenceMask.Length)
                    .Count(index => referenceMask[index] && !referenceCovered[index]),
                topologyScope = "Triangle submeshes; a triangle is in scope when at least one vertex has a positive weight to the regional or endpoint bone."
            };

            // A topology-changing build can renumber vertices. Its counts above remain useful,
            // but index-based differences are only defensible for the same indexed rest geometry.
            var referenceRest = SourceVectors(reference.sharedMesh);
            if (!rest.SequenceEqual(referenceRest) || !currentMask.SequenceEqual(referenceMask))
                return result;
            result.comparisonStatus = "comparable";
            result.removedTriangleCount = CountMissingTriangles(referenceTriangles, currentTriangles);
            result.addedTriangleCount = CountMissingTriangles(currentTriangles, referenceTriangles);
            var newlyOrphaned = Enumerable.Range(0, currentMask.Length)
                .Where(index => currentMask[index] && referenceCovered[index] && !currentCovered[index]);
            result.newlyOrphanedVertexCount = newlyOrphaned.Count();
            result.newlyOrphanedLocations = SampleWorldVertices(current, baked, newlyOrphaned);
            result.removedTriangleLocations = ReferenceTriangleLocations(current, baked, referenceTriangles, currentTriangles);
            var referenceBaked = BakeVertices(reference, referenceRest, sample);
            referencePose = (reference, referenceAvatar, referenceBaked);
            result.displacement = MeasureDisplacement(current, currentAvatar.transform, baked,
                reference, referenceAvatar.transform, referenceBaked, selected.Where(index => currentCovered[index] && referenceCovered[index]).ToList());
            return result;
        }

        private static object[] ReferenceTriangleLocations(SkinnedMeshRenderer current, Vector3[] baked,
            Dictionary<(int, int, int), int> reference, Dictionary<(int, int, int), int> remaining)
        {
            var toWorld = current.localToWorldMatrix;
            return reference.Where(pair => !remaining.TryGetValue(pair.Key, out var count) || pair.Value > count)
                .Select(pair => new[] { pair.Key.Item1, pair.Key.Item2, pair.Key.Item3 })
                .Where(indices => indices.All(index => index < baked.Length && Finite(baked[index])))
                .Take(LocationSampleLimit)
                .Select(indices => (object)new { vertexIndices = indices,
                    worldMeters = VectorPayload(toWorld.MultiplyPoint3x4((baked[indices[0]] + baked[indices[1]] + baked[indices[2]]) / 3f)) })
                .ToArray();
        }

        internal static bool[] InfluencedVertices(SkinnedMeshRenderer renderer, Animator avatar, HumanBodyBones[] scope)
        {
            var regionBones = new HashSet<Transform>(scope.Select(avatar.GetBoneTransform).Where(bone => bone != null));
            return InfluencedVertices(renderer, regionBones.Contains);
        }

        private static bool[] InfluencedVertices(SkinnedMeshRenderer renderer, Func<Transform, bool> matchesBone)
        {
            var mesh = renderer.sharedMesh;
            var matchingBones = renderer.bones.Select(matchesBone).ToArray();
            var counts = mesh.GetBonesPerVertex();
            var weights = mesh.GetAllBoneWeights();
            var result = new bool[mesh.vertexCount];
            var cursor = 0;
            for (var vertex = 0; vertex < counts.Length; vertex++)
            {
                var end = cursor + counts[vertex];
                for (; cursor < end; cursor++)
                {
                    var weight = weights[cursor];
                    if (weight.weight > 0f && matchingBones[weight.boneIndex])
                        result[vertex] = true;
                }
            }
            return result;
        }

        // Doubling the median bind-pose radius gives a thickness, independent of the limb's length or pose.
        internal static float? LimbRestDiameterMm(List<float> worldRadii)
        {
            if (worldRadii.Count == 0) return null;
            worldRadii.Sort();
            return (worldRadii[(worldRadii.Count - 1) / 2] + worldRadii[worldRadii.Count / 2]) * 1000f;
        }

        private static HashSet<Transform> MappedHumanoidBones(Animator avatar)
        {
            return new HashSet<Transform>(Enumerable.Range(0, (int)HumanBodyBones.LastBone)
                .Select(index => avatar.GetBoneTransform((HumanBodyBones)index)).Where(bone => bone != null));
        }

        private static HashSet<Transform> CollectSegmentBones(Transform segmentBone, HashSet<Transform> humanoidBones)
        {
            var bones = new HashSet<Transform>();
            if (segmentBone == null) return bones;
            var pending = new Stack<Transform>();
            pending.Push(segmentBone);
            while (pending.Count > 0)
            {
                var bone = pending.Pop();
                bones.Add(bone);
                for (var i = 0; i < bone.childCount; i++)
                {
                    var child = bone.GetChild(i);
                    if (!humanoidBones.Contains(child)) pending.Push(child);
                }
            }
            return bones;
        }

        private static bool[] RegionScopeMask(SkinnedMeshRenderer renderer, Animator avatar,
            (HumanBodyBones bone, HumanBodyBones end)[] axes, HashSet<Transform> humanoidBones)
        {
            var regionBones = new HashSet<Transform>();
            foreach (var (boneId, endId) in axes)
            {
                var bone = avatar.GetBoneTransform(boneId);
                if (bone != null)
                {
                    foreach (var segmentBone in CollectSegmentBones(bone, humanoidBones))
                    {
                        regionBones.Add(segmentBone);
                    }
                }
                var end = avatar.GetBoneTransform(endId);
                if (end != null) regionBones.Add(end);
            }
            return InfluencedVertices(renderer, regionBones.Contains);
        }

        private static HashSet<Transform> LimbSegmentBones(Animator avatar, HumanBodyBones segment)
        {
            if (segment is not (HumanBodyBones.LeftUpperArm or HumanBodyBones.RightUpperArm
                or HumanBodyBones.LeftLowerArm or HumanBodyBones.RightLowerArm
                or HumanBodyBones.LeftUpperLeg or HumanBodyBones.RightUpperLeg
                or HumanBodyBones.LeftLowerLeg or HumanBodyBones.RightLowerLeg))
                throw new ArgumentException("clothingRendererPaths requires a sided upper arm, forearm, thigh, or calf region.");
            var segmentBone = avatar.GetBoneTransform(segment);
            if (segmentBone == null) throw new ArgumentException("The requested Humanoid limb bone is missing.");
            return CollectSegmentBones(segmentBone, MappedHumanoidBones(avatar));
        }

        private static SkinnedMeshRenderer[] FindLimbCoveringClothing(SkinnedMeshRenderer body, Animator avatar,
            HashSet<Transform> limbBones, string[] clothingPaths, JArray excluded)
        {
            var garments = new HashSet<SkinnedMeshRenderer>();
            var covering = new List<SkinnedMeshRenderer>();
            foreach (var path in clothingPaths)
            {
                var item = ResolveExactObject(path);
                var renderers = item.GetComponents<SkinnedMeshRenderer>();
                if (!item.transform.IsChildOf(avatar.transform) || renderers.Length != 1 || renderers[0] == body
                    || !garments.Add(renderers[0]))
                    throw new ArgumentException($"Clothing path must identify one distinct skinned garment under the avatar: '{path}'.");
                var garment = renderers[0];
                if (!garment.enabled || !garment.gameObject.activeInHierarchy || garment.forceRenderingOff)
                {
                    excluded?.Add(new JObject { ["path"] = path, ["reason"] = "inactive_or_hidden" });
                    continue;
                }
                if (garment.sharedMesh == null)
                    throw new ArgumentException($"Active clothing mesh is missing: '{path}'.");
                var weighted = InfluencedVertices(garment, limbBones.Contains);
                var surface = TriangleVertexCoverage(garment.sharedMesh);
                if (Enumerable.Range(0, surface.Length).Any(index => surface[index] && weighted[index]))
                    covering.Add(garment);
                else excluded?.Add(new JObject { ["path"] = path, ["reason"] = "no_influenced_surface" });
            }
            return covering.ToArray();
        }

        private static Dictionary<(int, int, int), int> RegionTriangles(Mesh mesh, bool[] included)
        {
            var result = new Dictionary<(int, int, int), int>();
            VisitTriangles(mesh, (a, b, c) =>
            {
                if ((uint)a >= included.Length || (uint)b >= included.Length || (uint)c >= included.Length
                    || a == b || a == c || b == c || !included[a] && !included[b] && !included[c]) return;
                if (a > b) (a, b) = (b, a);
                if (b > c) (b, c) = (c, b);
                if (a > b) (a, b) = (b, a);
                var key = (a, b, c);
                result.TryGetValue(key, out var count);
                result[key] = count + 1;
            });
            return result;
        }

        private static int CountMissingTriangles(Dictionary<(int, int, int), int> baseline,
            Dictionary<(int, int, int), int> current)
        {
            var missing = 0;
            foreach (var pair in baseline)
            {
                current.TryGetValue(pair.Key, out var count);
                missing += Math.Max(0, pair.Value - count);
            }
            return missing;
        }

        internal static Vector3[] BakeVertices(SkinnedMeshRenderer renderer, Vector3[] rest = null, SampleMeshes sample = null)
        {
            var source = renderer.sharedMesh;
            var vertices = (sample ?? new SampleMeshes()).Read(renderer).vertices;
            // GetBonesPerVertex is a borrowed per-vertex view, not the variable-length influence list.
            var failure = AlignmentFailure(source, rest ?? SourceVectors(source), vertices, source.GetBonesPerVertex().Length);
            if (failure != null) throw new VertexAlignmentException(failure);
            return vertices;
        }

        private static object MeasureDisplacement(SkinnedMeshRenderer current, Transform currentRoot, Vector3[] currentVertices,
            SkinnedMeshRenderer reference, Transform referenceRoot, Vector3[] referenceVertices, List<int> selected)
        {
            var currentOrientation = Quaternion.Inverse(currentRoot.rotation);
            var referenceOrientation = Quaternion.Inverse(referenceRoot.rotation);
            var offsets = new List<Vector3>(selected.Count);
            foreach (var index in selected)
            {
                if (index >= currentVertices.Length || index >= referenceVertices.Length) continue;
                var currentPoint = currentOrientation * (current.transform.TransformPoint(currentVertices[index]) - currentRoot.position);
                var referencePoint = referenceOrientation * (reference.transform.TransformPoint(referenceVertices[index]) - referenceRoot.position);
                var delta = currentPoint - referencePoint;
                if (Finite(delta)) offsets.Add(delta);
            }
            return new
            {
                measuredVertexCount = offsets.Count,
                magnitudeMetersP95 = Quantile(offsets.Select(offset => offset.magnitude), 0.95f),
                signedMeters = new
                {
                    x = Distribution(offsets.Select(offset => offset.x)),
                    y = Distribution(offsets.Select(offset => offset.y)),
                    z = Distribution(offsets.Select(offset => offset.z))
                },
                coordinateSpace = "Meters along each Avatar root's positive X/Y/Z axes after aligning the roots. Compare matching poses for shape-only changes."
            };
        }

        private static object Distribution(IEnumerable<float> values)
        {
            var sorted = values.OrderBy(value => value).ToArray();
            return new { p05 = QuantileSorted(sorted, 0.05f), median = QuantileSorted(sorted, 0.50f), p95 = QuantileSorted(sorted, 0.95f) };
        }

        private static float? Quantile(IEnumerable<float> values, float percentile) =>
            QuantileSorted(values.OrderBy(value => value).ToArray(), percentile);

        private static float? QuantileSorted(float[] sorted, float percentile) =>
            sorted.Length == 0 ? (float?)null : sorted[Mathf.RoundToInt((sorted.Length - 1) * percentile)];

        private static GameObject ResolveExactObject(string path)
        {
            var target = ComponentCrudCore.ResolveGameObject(path);
            if (!string.Equals(ComponentCrudCore.GetHierarchyPath(target.transform), path.Trim().Replace('\\', '/').Trim('/'),
                    StringComparison.Ordinal))
                throw new ArgumentException($"An exact hierarchy path is required: '{path}'.");
            return target;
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

        private static object MeasureFoot(SkinnedMeshRenderer body, Animator animator, Vector3[] baked, bool left,
            JObject plane, string[] shoePaths, (SkinnedMeshRenderer renderer, Animator avatar, Vector3[] baked) referencePose, SampleMeshes meshes)
        {
            var origin = ReadPlaneVector(plane, "point");
            var normal = ReadPlaneVector(plane, "normal").normalized;
            if (!Finite(normal) || normal == Vector3.zero)
                throw new ArgumentException("referencePlane.normal must have a direction.");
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
            var referenceSurface = referenceAvatar == null ? null :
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
            var forefoot = longitudinal.Skip(longitudinal.Length - samplesPerEnd).Where(bodySurface.ContainsKey).ToArray();
            var sole = new List<float>();
            var resolvedShoes = new List<string>();
            var inactiveShoes = new List<string>();

            if (shoePaths.Length != 0)
            {
                var opposite = animator.GetBoneTransform(left ? HumanBodyBones.RightFoot : HumanBodyBones.LeftFoot);
                if (opposite == null) throw new ArgumentException("Both Humanoid foot bones are required to scope shoe vertices to one side.");
                var sideDirection = Vector3.ProjectOnPlane(foot.position - opposite.position, normal).normalized;
                if (sideDirection == Vector3.zero) throw new ArgumentException("The reference plane cannot separate the Humanoid feet.");
                var midpoint = (foot.position + opposite.position) * 0.5f;
                foreach (var path in shoePaths)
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
                    var points = renderers[0] is SkinnedMeshRenderer shoe ? BakeVertices(shoe, sample: meshes) : SourceVectors(mesh);
                    foreach (var sample in SurfaceVertices(mesh, points, target.transform))
                    {
                        if (Vector3.Dot(sample.point - midpoint, sideDirection) > 0f) sole.Add(Height(sample.point));
                    }
                    resolvedShoes.Add(resolvedPath);
                }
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
                heelHeightMeters = Quantile(heelHeights, 0.50f),
                forefootHeightMeters = Quantile(forefootHeights, 0.50f),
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
                heightScope = "Signed distance along the stated world plane normal. Heel and forefoot use medians of the posterior and anterior thirds, paired by reference vertex when available. Sole is the lowest sampled active footwear point on this side."
            };
        }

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

        internal static bool[] TriangleVertexCoverage(Mesh mesh)
        {
            var covered = new bool[mesh.vertexCount];
            VisitTriangles(mesh, (a, b, c) =>
            {
                if ((uint)a >= covered.Length || (uint)b >= covered.Length || (uint)c >= covered.Length
                    || a == b || a == c || b == c) return;
                covered[a] = covered[b] = covered[c] = true;
            });
            return covered;
        }

        internal static void VisitTriangles(Mesh mesh, Action<int, int, int> visit)
        {
            if (mesh.isReadable)
            {
                for (var submesh = 0; submesh < mesh.subMeshCount; submesh++)
                {
                    if (mesh.GetTopology(submesh) != MeshTopology.Triangles) continue;
                    var indices = mesh.GetTriangles(submesh);
                    for (var index = 0; index + 2 < indices.Length; index += 3)
                        visit(indices[index], indices[index + 1], indices[index + 2]);
                }
                return;
            }

            using (var meshDataArray = MeshUtility.AcquireReadOnlyMeshData(mesh))
            {
                var data = meshDataArray[0];
                for (var submesh = 0; submesh < data.subMeshCount; submesh++)
                {
                    var descriptor = data.GetSubMesh(submesh);
                    if (descriptor.topology != MeshTopology.Triangles || descriptor.indexCount == 0) continue;
                    using var indices = new NativeArray<int>(descriptor.indexCount, Allocator.Temp);
                    data.GetIndices(indices, submesh, applyBaseVertex: true);
                    for (var i = 0; i + 2 < indices.Length; i += 3)
                        visit(indices[i], indices[i + 1], indices[i + 2]);
                }
            }
        }

        internal static Vector3[] SourceVectors(Mesh mesh, bool normals = false)
        {
            if (mesh.isReadable) return normals ? mesh.normals : mesh.vertices;
            using var snapshot = MeshUtility.AcquireReadOnlyMeshData(mesh);
            var data = snapshot[0];
            if (normals && !data.HasVertexAttribute(VertexAttribute.Normal)) return Array.Empty<Vector3>();
            using var buffer = new NativeArray<Vector3>(data.vertexCount, Allocator.Temp);
            if (normals) data.GetNormals(buffer);
            else data.GetVertices(buffer);
            return buffer.ToArray();
        }

        private static Dictionary<int, Vector3> FootSurface(SkinnedMeshRenderer body, Animator avatar, Vector3[] baked,
            HumanBodyBones footBone, HumanBodyBones toeBone)
        {
            var foot = avatar.GetBoneTransform(footBone);
            var toes = avatar.GetBoneTransform(toeBone);
            var humanoidBones = MappedHumanoidBones(avatar);
            var footBones = new HashSet<Transform>();
            foreach (var item in CollectSegmentBones(foot, humanoidBones)) footBones.Add(item);
            foreach (var item in CollectSegmentBones(toes, humanoidBones)) footBones.Add(item);
            var bones = body.bones;
            var weights = body.sharedMesh.boneWeights;
            return SurfaceVertices(body.sharedMesh, baked, body.transform).Where(sample =>
                sample.index < weights.Length && IsFootBone(DominantBone(weights[sample.index]), bones, footBones))
                .ToDictionary(sample => sample.index, sample => sample.point);
        }

        private static bool IsFootBone(int index, Transform[] bones, HashSet<Transform> footBones) =>
            index >= 0 && index < bones.Length && bones[index] != null && footBones.Contains(bones[index]);

        private static IEnumerable<(int index, Vector3 point)> SurfaceVertices(Mesh mesh, Vector3[] vertices, Transform transform)
        {
            var covered = TriangleVertexCoverage(mesh);
            for (var index = 0; index < vertices.Length && index < covered.Length; index++)
            {
                if (!covered[index]) continue;
                var point = transform.TransformPoint(vertices[index]);
                if (Finite(point)) yield return (index, point);
            }
        }
    }
}
