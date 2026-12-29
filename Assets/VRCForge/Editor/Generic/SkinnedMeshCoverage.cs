using System;
using System.Collections.Generic;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEngine;

namespace VRCForge.Editor
{
    internal static class SkinnedMeshCoverage
    {
        private sealed class Candidate
        {
            internal SkinnedMeshRenderer Renderer;
            internal HashSet<int> Surface;
            internal object Evidence;
        }

        internal sealed class Result
        {
            internal JObject MeshCoverage;
            internal object BlendshapeSyncCoverage;
        }

        internal static Result Measure(SkinnedMeshRenderer body, Animator avatar,
            (Transform bone, Transform end)[] axes, HashSet<Transform> humanoidBones,
            bool[] bodyRegionScope, bool[] bodyTriangleCoverage, Renderer[] explicitOuters,
            SkinnedMeshRegionInspection.SampleMeshes sample)
        {
            var timer = System.Diagnostics.Stopwatch.StartNew();
            var bodyPath = ComponentCrudCore.GetHierarchyPath(body.transform);
            var avatarPath = ComponentCrudCore.GetHierarchyPath(avatar.transform);
            var bodyBounds = RegionBounds(body, bodyRegionScope, bodyTriangleCoverage, sample);
            var explicitSet = new HashSet<Renderer>(explicitOuters);
            var candidates = new List<Candidate>();
            var excluded = new JArray();
            var discoveryComplete = bodyBounds.HasValue;
            var renderers = avatar.GetComponentsInChildren<SkinnedMeshRenderer>(true);
            foreach (var renderer in renderers)
            {
                if (renderer == null || renderer == body || explicitSet.Contains(renderer)) continue;
                var path = ComponentCrudCore.GetHierarchyPath(renderer.transform);
                if (!renderer.enabled || !renderer.gameObject.activeInHierarchy || renderer.forceRenderingOff
                    || renderer.shadowCastingMode == UnityEngine.Rendering.ShadowCastingMode.ShadowsOnly)
                {
                    excluded.Add(new JObject { ["path"] = path, ["reason"] = "inactive_or_hidden" });
                    continue;
                }
                if (renderer.sharedMesh == null)
                {
                    excluded.Add(new JObject { ["path"] = path, ["reason"] = "missing_mesh" });
                    discoveryComplete = false;
                    continue;
                }

                try
                {
                    var scope = SkinnedMeshRegionInspection.RegionScopeMask(renderer, avatar, axes, humanoidBones);
                    var covered = SkinnedMeshRegionInspection.TriangleVertexCoverage(renderer.sharedMesh);
                    var influencedSurface = Enumerable.Range(0, Math.Min(scope.Length, covered.Length))
                        .Where(index => scope[index] && covered[index]).ToHashSet();
                    var triangleCount = 0;
                    SkinnedMeshRegionInspection.VisitTriangles(renderer.sharedMesh, (a, b, c) =>
                    {
                        if ((uint)a < scope.Length && (uint)b < scope.Length && (uint)c < scope.Length
                            && (scope[a] || scope[b] || scope[c])) triangleCount++;
                    });
                    if (influencedSurface.Count == 0 || triangleCount == 0)
                    {
                        excluded.Add(new JObject { ["path"] = path, ["reason"] = "no_triangle_surface_weighted_to_measured_bone_region" });
                        continue;
                    }
                    var candidateBounds = RegionBounds(renderer, scope, covered, sample);
                    if (!candidateBounds.HasValue)
                    {
                        excluded.Add(new JObject { ["path"] = path, ["reason"] = "region_surface_unmeasurable" });
                        discoveryComplete = false;
                        continue;
                    }
                    var expandedBodyBounds = bodyBounds.Value;
                    expandedBodyBounds.Expand(SkinnedMeshLayerFit.Reach * 2f);
                    if (!expandedBodyBounds.Intersects(candidateBounds.Value))
                    {
                        excluded.Add(new JObject { ["path"] = path, ["reason"] = "no_spatial_overlap_with_measured_body_region" });
                        continue;
                    }
                    candidates.Add(new Candidate
                    {
                        Renderer = renderer,
                        Surface = influencedSurface,
                        Evidence = new
                        {
                            path,
                            rendererComponentIndex = SkinnedMeshLayerFit.RendererComponentIndex(renderer),
                            weightedSurfaceVertexCount = influencedSurface.Count,
                            weightedTriangleCount = triangleCount
                        }
                    });
                }
                catch (Exception exception)
                {
                    excluded.Add(new JObject { ["path"] = path, ["reason"] = "candidate_inspection_failed",
                        ["errorType"] = exception.GetType().Name });
                    discoveryComplete = false;
                }
            }

            var discoveryMs = timer.Elapsed.TotalMilliseconds;
            var fitTiming = new SkinnedMeshLayerFit.Timing();
            timer.Restart();
            var pairRows = new JArray();
            var unmeasured = new JArray();
            var bodyOuters = explicitOuters.Concat(candidates.Select(item => item.Renderer)).ToArray();
            var candidateKeys = candidates.Select(item => (ComponentCrudCore.GetHierarchyPath(item.Renderer.transform),
                SkinnedMeshLayerFit.RendererComponentIndex(item.Renderer))).ToHashSet();
            var explicitPaths = explicitOuters.Select(item => ComponentCrudCore.GetHierarchyPath(item.transform)).ToArray();
            var expected = bodyOuters.Length + candidates.Count * explicitPaths.Length;

            void MeasurePairs(Renderer inner, Renderer[] outers, Func<int, bool> scope)
            {
                if (outers.Length == 0) return;
                var receipt = JObject.FromObject(SkinnedMeshLayerFit.Measure(inner, outers, scope,
                    compareEachOuterToInner: true, sample: sample, timing: fitTiming));
                foreach (var pair in receipt["activeLayerPairs"].Concat(receipt["unmeasuredDeclaredPairs"]))
                {
                    var key = ((string)pair["outerPath"], (int)pair["outerRendererComponentIndex"]);
                    pair["relationship"] = inner != body ? "candidate_retained_layer_to_outer"
                        : candidateKeys.Contains(key) ? "body_to_candidate_retained_layer" : "body_to_outer";
                    var rows = (string)pair["status"] == "not_tested" ? unmeasured : pairRows;
                    rows.Add(pair);
                }
            }
            MeasurePairs(body, bodyOuters, index => bodyRegionScope[index] && bodyTriangleCoverage[index]);
            foreach (var candidate in candidates)
                MeasurePairs(candidate.Renderer, explicitOuters, candidate.Surface.Contains);
            var pairMs = timer.Elapsed.TotalMilliseconds;
            var received = pairRows.Count + unmeasured.Count;

            var meshCoverage = new JObject
            {
                ["schema"] = "vrcforge.mesh_coverage.v1",
                ["avatarPath"] = avatarPath,
                ["bodyPath"] = bodyPath,
                ["outerPaths"] = new JArray(explicitPaths),
                ["retainedPaths"] = new JArray(candidates.Select(item => ComponentCrudCore.GetHierarchyPath(item.Renderer.transform))),
                ["retainedCandidates"] = JArray.FromObject(candidates.Select(item => item.Evidence).ToArray()),
                ["retainedLayerInterpretation"] = "Candidate retained renderers are classified by same-avatar bone-weighted triangle surface and spatial overlap; no garment type is inferred from names.",
                ["pairs"] = pairRows,
                ["excludedPaths"] = excluded,
                ["unmeasuredPairs"] = unmeasured,
                ["candidateDiscoveryComplete"] = discoveryComplete,
                ["expectedPairCount"] = expected,
                ["receivedPairReceiptCount"] = received,
                ["complete"] = discoveryComplete && expected > 0 && unmeasured.Count == 0 && pairRows.Count == expected,
                ["searchReachMm"] = SkinnedMeshLayerFit.Reach * 1000f,
                ["timingMs"] = new JObject { ["candidateDiscovery"] = discoveryMs, ["pairs"] = pairMs,
                    ["surfaceBuild"] = fitTiming.SurfaceMs, ["rays"] = fitTiming.RayMs, ["crossings"] = fitTiming.CrossingMs }
            };
            var driverRenderers = candidates.Select(item => item.Renderer)
                .Concat(explicitOuters.OfType<SkinnedMeshRenderer>()).Distinct().ToArray();
            var syncCoverage = BlendshapeDriverScanner.InspectSameNamedShapeDriverCoverage(avatar.transform, body, driverRenderers);
            return new Result { MeshCoverage = meshCoverage, BlendshapeSyncCoverage = syncCoverage };
        }

        private static Bounds? RegionBounds(SkinnedMeshRenderer renderer, bool[] scope, bool[] covered,
            SkinnedMeshRegionInspection.SampleMeshes sample)
        {
            var baked = sample.Read(renderer).vertices;
            var world = renderer.localToWorldMatrix;
            var found = false;
            var bounds = default(Bounds);
            for (var index = 0; index < Math.Min(Math.Min(scope.Length, covered.Length), baked.Length); index++)
            {
                if (!scope[index] || !covered[index] || !SkinnedMeshRegionInspection.Finite(baked[index])) continue;
                var point = world.MultiplyPoint3x4(baked[index]);
                if (!SkinnedMeshRegionInspection.Finite(point)) continue;
                if (!found) { bounds = new Bounds(point, Vector3.zero); found = true; }
                else bounds.Encapsulate(point);
            }
            return found ? bounds : (Bounds?)null;
        }
    }
}
