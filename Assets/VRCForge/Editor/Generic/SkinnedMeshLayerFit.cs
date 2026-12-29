using System;
using System.Collections.Generic;
using System.Linq;
using System.Diagnostics;
using System.Threading.Tasks;
using UnityEngine;

namespace VRCForge.Editor
{
    internal static partial class SkinnedMeshLayerFit
    {
        private const float Contact = 0.0005f;
        private const float OpeningGuard = 0.001f;
        internal const float Reach = 0.060f;
        private const float Facing = 0.25f;
        private const float PositionEpsilon = 1e-7f;
        private const int EvidenceSamples = 12;

        internal static int RendererComponentIndex(Renderer renderer) =>
            Array.IndexOf(renderer.GetComponents<Renderer>(), renderer);

        internal sealed class Timing
        {
            internal double SurfaceMs, RayMs, CrossingMs;
        }

        internal static object Measure(Renderer inner, IReadOnlyList<Renderer> orderedOuter,
            Func<int, bool> firstLayerScope = null, Vector3[] firstLayerBakedVertices = null,
            Vector3[] firstLayerBakedNormals = null, bool compareEachOuterToInner = false, Vector3? upDirection = null,
            SkinnedMeshRegionInspection.SampleMeshes sample = null, Timing timing = null)
        {
            var layers = new[] { inner }.Concat(orderedOuter).ToArray();
            var paths = layers.Select(renderer => ComponentCrudCore.GetHierarchyPath(renderer.transform)).ToArray();
            var componentIndices = layers.Select(RendererComponentIndex).ToArray();
            var active = layers.Select(renderer => renderer.enabled && renderer.gameObject.activeInHierarchy
                && !renderer.forceRenderingOff && renderer.shadowCastingMode != UnityEngine.Rendering.ShadowCastingMode.ShadowsOnly).ToArray();
            var measured = new List<PairResult>();
            var missing = new List<object>();
            var previous = -1;
            Surface previousSurface = null;
            // Valid only within this call, with a single inner surface and a fixed orientation.
            uint?[] visible = null;
            var timer = timing == null ? null : new Stopwatch();
            for (var i = 0; i < layers.Length; i++)
            {
                var declaredInner = compareEachOuterToInner ? 0 : i - 1;
                if (i > 0 && (!active[declaredInner] || !active[i]))
                    missing.Add(new { innerPath = paths[declaredInner], outerPath = paths[i],
                        innerRendererComponentIndex = componentIndices[declaredInner],
                        outerRendererComponentIndex = componentIndices[i], status = "not_tested" });
                if (!active[i]) continue;
                if (compareEachOuterToInner && i > 0 && !active[0]) continue;
                timer?.Restart();
                Surface surface;
                if (i == 0 && (firstLayerBakedVertices != null || firstLayerBakedNormals != null))
                    surface = Surface.Read(layers[i], firstLayerBakedVertices, firstLayerBakedNormals, sample);
                else if (sample == null)
                    surface = Surface.Read(layers[i]);
                else if (!sample.Surfaces.TryGetValue(layers[i], out surface))
                    sample.Surfaces[layers[i]] = surface = Surface.Read(layers[i], sample: sample);
                if (timing != null) timing.SurfaceMs += timer.Elapsed.TotalMilliseconds;
                if (previous >= 0)
                {
                    if (compareEachOuterToInner && orderedOuter.Count > 1 && visible == null)
                        visible = new uint?[previousSurface.points.Length];
                    measured.Add(MeasurePair(paths[previous], previousSurface, componentIndices[previous],
                        paths[i], surface, componentIndices[i],
                        previous == 0 ? firstLayerScope : null, layers[previous].transform.rotation,
                        (upDirection ?? Vector3.up).normalized, visible: visible, timing: timing));
                }
                if (!compareEachOuterToInner || i == 0)
                {
                    previous = i;
                    previousSurface = surface;
                }
            }

            var status = measured.Any(pair => pair.confirmedProtrudingCount > 0) ? "protrusion" :
                missing.Count != 0 || measured.Count == 0 || measured.Any(pair => pair.indeterminateCount > 0)
                    ? "indeterminate" : "clear_in_measured_scope";
            return new
            {
                status,
                declaredLayers = paths.Select((path, index) => new { path,
                    rendererComponentIndex = componentIndices[index], active = active[index] }).ToArray(),
                activeLayerPairs = measured,
                unmeasuredDeclaredPairs = missing,
                comparesEachOuterToInner = compareEachOuterToInner,
                contactToleranceMm = Contact * 1000,
                openEdgeGuardMm = OpeningGuard * 1000,
                localSearchMm = Reach * 1000
            };
        }

        private static PairResult MeasurePair(string innerPath, Surface inner, int innerRendererComponentIndex,
            string outerPath, Surface outer, int outerRendererComponentIndex,
            Func<int, bool> scope, Quaternion orientation, Vector3 up, List<Witness> all = null,
            uint?[] visible = null, Timing timing = null)
        {
            var timer = timing == null ? null : Stopwatch.StartNew();
            var directions = Directions(orientation);
            var observations = new Sample[inner.points.Length];
            // Scope may read Unity objects. Evaluate it on the Editor thread before
            // handing only immutable geometry and disjoint result slots to workers.
            for (var i = 0; i < observations.Length; i++)
                if (inner.covered[i] && (scope == null || scope(i))) observations[i] = new Sample();
            Parallel.For(0, observations.Length, i =>
            {
                var sample = observations[i];
                if (sample == null) return;
                var point = inner.points[i];
                var mask = visible?[i];
                if (!mask.HasValue)
                {
                    uint clear = 0;
                    for (var view = 0; view < directions.Length; view++)
                    {
                        var direction = directions[view];
                        if (Vector3.Dot(inner.normals[i], direction) < Facing) continue;
                        var self = InnerOrOuterHit(inner, point, direction, false);
                        if (self.face >= 0 && self.offset > Contact) continue;
                        clear |= 1u << view;
                    }
                    mask = clear;
                    if (visible != null) visible[i] = clear;
                }
                for (var view = 0; view < directions.Length; view++)
                {
                    if ((mask.Value & (1u << view)) == 0) continue;
                    var direction = directions[view];
                    var cover = InnerOrOuterHit(outer, point, direction, true);
                    if (cover.face < 0) continue;
                    if (outer.NearOpening(point + cover.offset * direction))
                    {
                        sample.opening = true;
                        continue;
                    }

                    sample.hasCoverage = true;
                    if (cover.offset < -Contact) sample.outward |= 1u << view;
                    if (cover.offset > Contact)
                        sample.gap = Mathf.Min(sample.gap, cover.offset * Vector3.Dot(direction, outer.faces[cover.face].normal));
                }
            });
            if (timing != null)
            {
                timing.RayMs += timer.Elapsed.TotalMilliseconds;
                timer.Restart();
            }

            // Both directions matter: a narrow outer triangle may cross the interior of an inner triangle
            // without crossing any edge of the latter.
            DetectCrossings(inner, outer, observations, directions, false);
            DetectCrossings(outer, inner, observations, directions, true);
            if (timing != null) timing.CrossingMs += timer.Elapsed.TotalMilliseconds;
            var result = new PairResult { innerPath = innerPath, outerPath = outerPath,
                innerRendererComponentIndex = innerRendererComponentIndex,
                outerRendererComponentIndex = outerRendererComponentIndex };
            var gaps = new List<float>();
            var witnesses = new List<Witness>();
            for (var i = 0; i < observations.Length; i++)
            {
                var sample = observations[i];
                if (sample == null) continue;
                result.candidateVertexCount++;
                if (sample.witness != null)
                {
                    witnesses.Add(sample.witness);
                    continue;
                }
                if (!sample.touches && sample.outward == 0 && !float.IsPositiveInfinity(sample.gap))
                {
                    gaps.Add(sample.gap * 1000);
                    continue;
                }
                var reason = sample.touches ? "intersection_with_unresolved_layer_side" :
                    sample.outward != 0 ? "outward_projection_without_intersection" :
                    sample.hasCoverage ? "touching_or_near_contact" :
                    sample.opening ? "open_edge" : "no_oriented_cover";
                result.indeterminateByReason.TryGetValue(reason, out var count);
                result.indeterminateByReason[reason] = count + 1;
                if (!result.indeterminateVertexSamples.TryGetValue(reason, out var samples))
                    result.indeterminateVertexSamples[reason] = samples = new List<int>();
                if (samples.Count < EvidenceSamples) samples.Add(i);
            }

            result.confirmedClearCount = gaps.Count;
            result.confirmedProtrudingCount = witnesses.Count;
            result.indeterminateCount = result.candidateVertexCount - gaps.Count - witnesses.Count;
            result.status = witnesses.Count != 0 ? "protrusion" : result.indeterminateCount > 0 || result.candidateVertexCount == 0
                ? "indeterminate" : "clear_in_measured_scope";
            witnesses.Sort((a, b) => b.normalDepthMm.CompareTo(a.normalDepthMm));
            result.maximumConfirmedDepthMm = witnesses.Count == 0 ? (float?)null : witnesses[0].normalDepthMm;
            result.confirmedUpperProtrusionCount = witnesses.Count(witness => Vector3.Dot(witness.normal, up) >= Facing);
            result.confirmedLowerProtrusionCount = witnesses.Count(witness => Vector3.Dot(witness.normal, up) <= -Facing);
            result.confirmedLateralProtrusionCount = witnesses.Count - result.confirmedUpperProtrusionCount - result.confirmedLowerProtrusionCount;
            all?.AddRange(witnesses);
            result.crossingWitnesses = witnesses.Take(EvidenceSamples).ToArray();
            result.witnessesTruncated = witnesses.Count > result.crossingWitnesses.Length;
            result.indeterminateSamplesTruncated = result.indeterminateCount > result.indeterminateVertexSamples.Sum(pair => pair.Value.Count);
            gaps.Sort();
            result.gapMm = gaps.Count == 0 ? null : new
            {
                measuredVertices = gaps.Count,
                median = Quantile(gaps, 0.5f),
                p95 = Quantile(gaps, 0.95f),
                maximum = gaps[gaps.Count - 1]
            };
            return result;
        }

        private static float Quantile(List<float> sorted, float probability)
        {
            var index = (sorted.Count - 1) * probability;
            var lower = Mathf.FloorToInt(index);
            return Mathf.Lerp(sorted[lower], sorted[Mathf.CeilToInt(index)], index - lower);
        }

        private static Vector3[] Directions(Quaternion orientation)
        {
            var directions = new List<Vector3>(26);
            for (var x = -1; x <= 1; x++)
                for (var y = -1; y <= 1; y++)
                    for (var z = -1; z <= 1; z++)
                        if (x != 0 || y != 0 || z != 0)
                            directions.Add(orientation * new Vector3(x, y, z).normalized);
            return directions.ToArray();
        }

        private sealed class PairResult
        {
            public string innerPath;
            public string outerPath;
            public int innerRendererComponentIndex;
            public int outerRendererComponentIndex;
            public string status;
            public int candidateVertexCount;
            public int confirmedClearCount;
            public int confirmedProtrudingCount;
            public int confirmedUpperProtrusionCount;
            public int confirmedLowerProtrusionCount;
            public int confirmedLateralProtrusionCount;
            public int indeterminateCount;
            public readonly Dictionary<string, int> indeterminateByReason = new();
            public readonly Dictionary<string, List<int>> indeterminateVertexSamples = new();
            public bool indeterminateSamplesTruncated;
            public float? maximumConfirmedDepthMm;
            public object gapMm;
            public Witness[] crossingWitnesses;
            public bool witnessesTruncated;
        }

        private sealed class Sample
        {
            internal bool hasCoverage, opening, touches;
            internal float gap = float.PositiveInfinity;
            internal uint outward;
            internal Witness witness;
        }

        private sealed class Witness
        {
            public int innerVertexIndex;
            public int[] innerEdgeVertexIndices;
            public int? innerTriangleIndex;
            public int[] outerEdgeVertexIndices;
            public int outerTriangleIndex;
            public int[] outerTriangleVertexIndices;
            public object intersectionMeters;
            internal Vector3 normal;
            public object outwardNormal => new { x = normal.x, y = normal.y, z = normal.z };
            public float normalDepthMm;
        }

        private static (int face, float offset) InnerOrOuterHit(Surface surface, Vector3 point, Vector3 direction, bool requireFacing)
        {
            var ray = new Segment(point - Reach * direction, point + Reach * direction);
            var best = -1;
            var largest = float.NegativeInfinity;
            surface.faceIndex.Query(ray, index =>
            {
                var face = surface.faces[index];
                if (requireFacing && Vector3.Dot(face.normal, direction) < Facing) return;
                if (!face.Raycast(point, direction, out var offset) || offset < -Reach || offset > Reach || offset <= largest) return;
                largest = offset;
                best = index;
            });
            return (best, largest);
        }

        private static void DetectCrossings(Surface source, Surface target, Sample[] observations, Vector3[] views, bool reversed)
        {
            foreach (var edge in source.edges.Values)
            {
                if (!reversed && observations[edge.a] == null && observations[edge.b] == null) continue;
                var a = source.points[edge.a];
                var b = source.points[edge.b];
                var segment = new Segment(a, b);
                target.faceIndex.Query(segment, index =>
                {
                    var face = target.faces[index];
                    if (!face.Crosses(a, b, out var intersection, out var first, out var last)) return;
                    if (!reversed)
                    {
                        MarkTouched(observations, edge.a);
                        MarkTouched(observations, edge.b);
                        if (!target.NearOpening(intersection))
                        {
                            var endpoint = first > last ? edge.a : edge.b;
                            Confirm(observations, endpoint, source.points[endpoint], views, face, intersection,
                                Mathf.Max(first, last), edge, null, null);
                        }
                        return;
                    }
                    MarkTouched(observations, face.a);
                    MarkTouched(observations, face.b);
                    MarkTouched(observations, face.c);
                    if (source.NearOpening(intersection)) return;
                    foreach (var outerFaceId in edge.faces)
                    {
                        var outerFace = source.faces[outerFaceId];
                        ConfirmReversed(face.a);
                        ConfirmReversed(face.b);
                        ConfirmReversed(face.c);
                        void ConfirmReversed(int vertex)
                        {
                            var point = target.points[vertex];
                            var depth = Vector3.Dot(point - intersection, outerFace.normal);
                            Confirm(observations, vertex, point, views, outerFace, intersection, depth, null, face.originalId, edge);
                        }
                    }
                });
            }
        }

        private static void MarkTouched(Sample[] observations, int index)
        {
            if (observations[index] != null) observations[index].touches = true;
        }

        private static void Confirm(Sample[] observations, int index, Vector3 point, Vector3[] views,
            Face outerFace, Vector3 intersection, float depth, Edge innerEdge, int? innerFace, Edge outerEdge)
        {
            var sample = observations[index];
            if (sample == null || sample.outward == 0 || depth <= Contact ||
                (sample.witness != null && depth <= sample.witness.normalDepthMm / 1000)) return;

            for (var view = 0; view < views.Length; view++)
            {
                if ((sample.outward & (1u << view)) == 0 || Vector3.Dot(outerFace.normal, views[view]) < Facing ||
                    !outerFace.Raycast(point, views[view], out var offset) || offset >= -Contact || offset < -Reach) continue;

                sample.witness = new Witness
                {
                    innerVertexIndex = index,
                    innerEdgeVertexIndices = innerEdge == null ? null : new[] { innerEdge.a, innerEdge.b },
                    innerTriangleIndex = innerFace,
                    outerEdgeVertexIndices = outerEdge == null ? null : new[] { outerEdge.a, outerEdge.b },
                    outerTriangleIndex = outerFace.originalId,
                    outerTriangleVertexIndices = new[] { outerFace.a, outerFace.b, outerFace.c },
                    intersectionMeters = new { x = intersection.x, y = intersection.y, z = intersection.z },
                    normal = outerFace.normal,
                    normalDepthMm = depth * 1000
                };
                return;
            }
        }

        internal sealed class Surface
        {
            internal Vector3[] points, normals;
            internal Face[] faces;
            internal bool[] covered;
            internal SpatialIndex faceIndex;
            internal readonly Dictionary<(int, int), Edge> edges = new();
            private Line[] boundary;
            private SpatialIndex boundaryIndex;

            internal static Surface Read(Renderer renderer, Vector3[] bakedVertices = null, Vector3[] bakedNormals = null,
                SkinnedMeshRegionInspection.SampleMeshes sample = null)
            {
                Mesh temporary = null;
                Mesh mesh = null;
                try
                {
                    if (renderer is SkinnedMeshRenderer skin && skin.sharedMesh != null)
                    {
                        if (sample != null && bakedVertices == null)
                            (bakedVertices, bakedNormals) = sample.Read(skin);
                        if (bakedVertices != null && bakedVertices.Length == skin.sharedMesh.vertexCount)
                            mesh = skin.sharedMesh;
                        else
                        {
                            temporary = new Mesh();
                            skin.BakeMesh(temporary, false);
                            mesh = temporary;
                            bakedVertices = null;
                            bakedNormals = null;
                        }
                    }
                    else if (renderer.TryGetComponent<MeshFilter>(out var filter))
                        mesh = filter.sharedMesh;
                    if (mesh == null) throw new ArgumentException("The layered fit renderer has no mesh.");
                    var toWorld = renderer.localToWorldMatrix;
                    var points = (bakedVertices ?? SkinnedMeshRegionInspection.SourceVectors(mesh))
                        .Select(toWorld.MultiplyPoint3x4).ToArray();
                    var localNormals = bakedVertices == null
                        ? SkinnedMeshRegionInspection.SourceVectors(mesh, normals: true)
                        : bakedNormals ?? Array.Empty<Vector3>();
                    var normalToWorld = toWorld.inverse.transpose;
                    var normals = localNormals.Length == points.Length
                        ? localNormals.Select(value => normalToWorld.MultiplyVector(value).normalized).ToArray() : null;
                    return Build(mesh, toWorld.determinant < 0f, points, normals);
                }
                finally
                {
                    if (temporary != null) UnityEngine.Object.DestroyImmediate(temporary);
                }
            }

            private static Surface Build(Mesh mesh, bool reflected, Vector3[] points, Vector3[] normals)
            {
                var surface = new Surface { points = points, covered = new bool[points.Length] };
                var faces = new List<Face>();
                var raw = 0;
                SkinnedMeshRegionInspection.VisitTriangles(mesh, (a, b, c) =>
                {
                    var face = new Face(raw++, a, b, c, points, reflected);
                    if (face.valid) faces.Add(face);
                });

                surface.faces = faces.ToArray();
                surface.faceIndex = new SpatialIndex(surface.faces.Select(face => face.bounds).ToArray());
                if (normals == null) normals = new Vector3[points.Length];
                var estimated = new Vector3[points.Length];
                var alignment = 0f;
                foreach (var face in faces)
                    alignment += Vector3.Dot(face.areaNormal, normals[face.a] + normals[face.b] + normals[face.c]);
                for (var index = 0; index < surface.faces.Length; index++)
                {
                    var face = surface.faces[index];
                    if (alignment < 0) face.normal = -face.normal;
                    surface.covered[face.a] = surface.covered[face.b] = surface.covered[face.c] = true;
                    estimated[face.a] += face.normal;
                    estimated[face.b] += face.normal;
                    estimated[face.c] += face.normal;
                    surface.AddEdge(face.a, face.b, index);
                    surface.AddEdge(face.b, face.c, index);
                    surface.AddEdge(face.c, face.a, index);
                }
                for (var i = 0; i < normals.Length; i++)
                    if (normals[i].sqrMagnitude == 0) normals[i] = estimated[i].normalized;
                surface.normals = normals;
                surface.MeasureOpenEdges();
                return surface;
            }

            private void AddEdge(int a, int b, int face)
            {
                var key = a <= b ? (a, b) : (b, a);
                if (!edges.TryGetValue(key, out var edge)) edges[key] = edge = new Edge(key.Item1, key.Item2);
                edge.faces.Add(face);
            }

            private void MeasureOpenEdges()
            {
                const float weld = 0.000001f;
                var keys = new Dictionary<Vector3Int, int>();
                var mapping = new int[points.Length];
                for (var i = 0; i < points.Length; i++)
                {
                    var key = Vector3Int.RoundToInt(points[i] / weld);
                    if (!keys.TryGetValue(key, out var id)) keys[key] = id = i;
                    mapping[i] = id;
                }
                var counts = new Dictionary<(int, int), int>();
                foreach (var edge in edges.Values)
                {
                    var a = mapping[edge.a];
                    var b = mapping[edge.b];
                    if (a == b) continue;
                    var key = a <= b ? (a, b) : (b, a);
                    counts.TryGetValue(key, out var count);
                    counts[key] = count + edge.faces.Count;
                }
                boundary = counts.Where(pair => pair.Value == 1)
                    .Select(pair => new Line(points[pair.Key.Item1], points[pair.Key.Item2])).ToArray();
                boundaryIndex = new SpatialIndex(boundary.Select(line => new Box(line.a, line.b)).ToArray());
            }

            internal bool NearOpening(Vector3 point)
            {
                var delta = OpeningGuard * Vector3.one;
                var close = false;
                boundaryIndex.Query(new Box(point - delta, point + delta), index =>
                {
                    if (close) return;
                    var line = boundary[index];
                    var axis = line.b - line.a;
                    var nearest = line.a + Mathf.Clamp01(Vector3.Dot(point - line.a, axis) / axis.sqrMagnitude) * axis;
                    close = (nearest - point).sqrMagnitude <= OpeningGuard * OpeningGuard;
                });
                return close;
            }
        }

        internal sealed class Edge
        {
            internal readonly int a, b;
            internal readonly List<int> faces = new(2);
            internal Edge(int a, int b) { this.a = a; this.b = b; }
        }

        private readonly struct Line
        {
            internal readonly Vector3 a, b;
            internal Line(Vector3 a, Vector3 b) { this.a = a; this.b = b; }
        }

        internal sealed class Face
        {
            internal readonly int originalId, a, b, c;
            internal readonly Vector3 start, edge1, edge2, areaNormal;
            internal readonly Box bounds;
            internal readonly bool valid;
            internal Vector3 normal;
            private readonly float d00, d01, d11, inverse;

            internal Face(int id, int a, int b, int c, Vector3[] points, bool reflected)
            {
                originalId = id;
                this.a = a;
                this.b = b;
                this.c = c;
                start = points[a];
                edge1 = points[b] - start;
                edge2 = points[c] - start;
                bounds = new Box(Vector3.Min(start, Vector3.Min(points[b], points[c])),
                    Vector3.Max(start, Vector3.Max(points[b], points[c])));
                d00 = Vector3.Dot(edge1, edge1);
                d01 = Vector3.Dot(edge1, edge2);
                d11 = Vector3.Dot(edge2, edge2);
                var denominator = d00 * d11 - d01 * d01;
                valid = denominator > 1e-20f;
                inverse = valid ? 1f / denominator : 0f;
                areaNormal = Vector3.Cross(edge1, edge2) * (reflected ? -1f : 1f);
                normal = areaNormal.sqrMagnitude > 0f ? areaNormal / areaNormal.magnitude : Vector3.zero;
            }

            internal bool Raycast(Vector3 point, Vector3 direction, out float distance)
            {
                var alignment = Vector3.Dot(normal, direction);
                distance = 0f;
                if (Mathf.Abs(alignment) <= PositionEpsilon) return false;
                distance = Vector3.Dot(start - point, normal) / alignment;
                return Contains(point + distance * direction);
            }

            internal bool Crosses(Vector3 a, Vector3 b, out Vector3 point, out float first, out float last)
            {
                first = Vector3.Dot(a - start, normal);
                last = Vector3.Dot(b - start, normal);
                point = default;
                if (Mathf.Min(first, last) >= -PositionEpsilon || Mathf.Max(first, last) <= PositionEpsilon) return false;
                point = Vector3.LerpUnclamped(a, b, first / (first - last));
                return Contains(point);
            }

            private bool Contains(Vector3 point)
            {
                const float tolerance = 0.00005f;
                var offset = point - start;
                var first = Vector3.Dot(offset, edge1);
                var second = Vector3.Dot(offset, edge2);
                var u = (d11 * first - d01 * second) * inverse;
                var v = (d00 * second - d01 * first) * inverse;
                return u >= -tolerance && v >= -tolerance && u + v <= 1f + tolerance;
            }
        }

        internal readonly struct Box
        {
            internal readonly Vector3 min, max;
            internal Box(Vector3 a, Vector3 b) { min = Vector3.Min(a, b); max = Vector3.Max(a, b); }
            internal Vector3 Center => (min + max) * 0.5f;
            internal bool Overlaps(Box other) =>
                min.x <= other.max.x && max.x >= other.min.x && min.y <= other.max.y && max.y >= other.min.y &&
                min.z <= other.max.z && max.z >= other.min.z;
        }

        internal readonly struct Segment
        {
            private readonly Vector3 start, delta;
            internal Segment(Vector3 a, Vector3 b) { start = a; delta = b - a; }

            internal bool Overlaps(Box box)
            {
                var low = 0f;
                var high = 1f;
                return Clip(delta.x, start.x, box.min.x, box.max.x, ref low, ref high)
                    && Clip(delta.y, start.y, box.min.y, box.max.y, ref low, ref high)
                    && Clip(delta.z, start.z, box.min.z, box.max.z, ref low, ref high);
            }

            private static bool Clip(float axis, float origin, float lower, float upper, ref float low, ref float high)
            {
                var min = lower - PositionEpsilon - origin;
                var max = upper + PositionEpsilon - origin;
                if (Mathf.Abs(axis) <= PositionEpsilon) return !(min > 0f || max < 0f);
                var a = min / axis;
                var b = max / axis;
                low = Mathf.Max(low, Mathf.Min(a, b));
                high = Mathf.Min(high, Mathf.Max(a, b));
                return !(low > high);
            }
        }

        internal sealed class SpatialIndex
        {
            private readonly int[] order;
            private readonly Box[] boxes;
            private readonly Node root;
            private sealed class Node
            {
                internal Box box;
                internal int start, count;
                internal Node left, right;
            }

            internal SpatialIndex(Box[] boxes)
            {
                this.boxes = boxes;
                order = Enumerable.Range(0, boxes.Length).ToArray();
                if (boxes.Length == 0) return;
                var centers = boxes.Select(box => box.Center).ToArray();
                var axes = new[]
                {
                    Comparer<int>.Create((a, b) => centers[a].x.CompareTo(centers[b].x)),
                    Comparer<int>.Create((a, b) => centers[a].y.CompareTo(centers[b].y)),
                    Comparer<int>.Create((a, b) => centers[a].z.CompareTo(centers[b].z))
                };
                root = Build(0, boxes.Length, axes);
            }

            private Node Build(int start, int count, Comparer<int>[] axes)
            {
                var first = boxes[order[start]];
                var min = first.min;
                var max = first.max;
                for (var i = start + 1; i < start + count; i++)
                {
                    var box = boxes[order[i]];
                    min = Vector3.Min(min, box.min);
                    max = Vector3.Max(max, box.max);
                }
                var bounds = new Box(min, max);
                var node = new Node { box = bounds, start = start, count = count };
                if (count <= 8) return node;
                var size = bounds.max - bounds.min;
                var axis = size.x >= size.y ? (size.x >= size.z ? 0 : 2) : (size.y >= size.z ? 1 : 2);
                Array.Sort(order, start, count, axes[axis]);
                var half = count / 2;
                node.left = Build(start, half, axes);
                node.right = Build(start + half, count - half, axes);
                return node;
            }

            internal void Query(Segment segment, Action<int> callback)
            {
                Visit(root);
                void Visit(Node node)
                {
                    if (node == null || !segment.Overlaps(node.box)) return;
                    if (node.left != null)
                    {
                        Visit(node.left);
                        Visit(node.right);
                        return;
                    }
                    for (var i = node.start; i < node.start + node.count; i++)
                        if (segment.Overlaps(boxes[order[i]])) callback(order[i]);
                }
            }

            internal void Query(Box box, Action<int> callback)
            {
                Visit(root);
                void Visit(Node node)
                {
                    if (node == null || !box.Overlaps(node.box)) return;
                    if (node.left != null)
                    {
                        Visit(node.left);
                        Visit(node.right);
                        return;
                    }
                    for (var i = node.start; i < node.start + node.count; i++)
                        if (box.Overlaps(boxes[order[i]])) callback(order[i]);
                }
            }
        }
    }
}
