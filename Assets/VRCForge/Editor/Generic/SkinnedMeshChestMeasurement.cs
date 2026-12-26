using System;
using System.Collections.Generic;
using System.Linq;
using UnityEngine;

namespace VRCForge.Editor
{
    internal static class SkinnedMeshChestMeasurement
    {
        private const float WeldMeters = 0.000001f;
        private const float ApexBandMeters = 0.003f;
        private const float PoseToleranceMeters = 0.001f;

        private static HashSet<Transform> TorsoChain(Animator avatar, HumanBodyBones start)
        {
            var first = avatar.GetBoneTransform(start);
            var current = avatar.GetBoneTransform(HumanBodyBones.Neck);
            var chain = new HashSet<Transform>();
            if (!first || !current || !current.IsChildOf(first)) return chain;
            while (current != first)
            {
                chain.Add(current);
                current = current.parent;
            }
            chain.Add(first);
            return chain;
        }

        internal sealed class Result
        {
            public string status { get; set; }
            public string shapeStatus { get; set; }
            public object blendshapeWeights { get; set; }
            public string[] exclusiveBlendshapeNames { get; set; }
            public string[] activeBlendshapeNames { get; set; }
            public bool coActive => activeBlendshapeNames.Length > 1;
            public string stackingBasis => "Actual positive weights for the supplied mutually exclusive chest group.";
            public float apexDepthBandMeters => ApexBandMeters;
            public string heightsAndDistances => "Meters in anatomical right, up and forward axes.";
            public float? modelHeightMeters { get; set; }
            public string modelHeightBasis { get; set; }
            public int affectedVertexCount { get; set; }
            public Tape underbust { get; set; }
            public Tape bust { get; set; }
            public float? bustMinusUnderbustMeters { get; set; }
            public float? meanProjectionMeters { get; set; }
            public float? apexLateralSeparationMeters { get; set; }
            public object sides { get; set; }
            internal int[] FitIndices = Array.Empty<int>();
        }

        internal sealed class Tape
        {
            public string status { get; set; }
            public float levelMeters { get; set; }
            public float? tapeMeters { get; set; }
            public float? skinContourMeters { get; set; }
        }

        internal sealed class SizeKey
        {
            public string name { get; set; }
            public int index { get; set; }
            public float authoredFrameWeight { get; set; }
            public float chestDisplacementShare { get; set; }
            public float projectionDeltaMeters { get; set; }
            public float? tapeDeltaMeters { get; set; }
        }

        internal sealed class SourceSizing
        {
            public string status { get; set; }
            public int testedShapeCount { get; set; }
            public SizeKey[] keys { get; set; } = Array.Empty<SizeKey>();
        }

        internal static SourceSizing ClassifySourceSizeKeys(SkinnedMeshRenderer source, Mesh mesh)
        {
            var animator = source.GetComponentInParent<Animator>(true);
            if (animator == null || !animator.isHuman || !mesh.isReadable)
                return new SourceSizing { status = "source_geometry_unavailable" };
            var rest = mesh.vertices;
            var frame = new Frame(animator, source, rest);
            var torso = frame.Torso();
            var chestBone = animator.GetBoneTransform(HumanBodyBones.Chest);
            var spineBone = animator.GetBoneTransform(HumanBodyBones.Spine);
            var neckBone = animator.GetBoneTransform(HumanBodyBones.Neck);
            if (chestBone == null || spineBone == null || neckBone == null)
                return new SourceSizing { status = "source_chest_bones_unavailable" };
            var chest = frame.Point(chestBone.position);
            var spine = frame.Point(spineBone.position);
            var neck = frame.Point(neckBone.position);
            var torsoHeight = neck.y - spine.y;
            if (torsoHeight <= WeldMeters)
                return new SourceSizing { status = "source_chest_axis_unavailable" };

            var points = frame.MeshPoints(source, rest);
            var faces = TriangleIndices(mesh);
            var covered = SkinnedMeshRegionInspection.TriangleVertexCoverage(mesh);
            var influenced = SkinnedMeshRegionInspection.InfluencedVertices(source, TorsoChain(animator, HumanBodyBones.Spine).Contains);
            var anterior = new bool[points.Length];
            var side = new bool[points.Length];
            var frontRadius = new float[points.Length];
            for (var i = 0; i < points.Length; i++)
            {
                var point = points[i];
                var center = CenterAtHeight(torso, point.y);
                frontRadius[i] = point.z - center.y;
                anterior[i] = covered[i] && influenced[i] && frontRadius[i] > torsoHeight * 0.08f &&
                    point.y > Mathf.Lerp(spine.y, chest.y, 0.25f) && point.y < Mathf.Lerp(chest.y, neck.y, 0.90f);
                side[i] = point.x >= center.x;
            }
            if (anterior.Count(value => value) < 6)
                return new SourceSizing { status = "source_chest_surface_unavailable" };

            var deltas = new Vector3[points.Length];
            var deformed = new Vector3[points.Length];
            var localOrigin = frame.Point(source.transform.position);
            var keys = new List<SizeKey>();
            for (var shape = 0; shape < mesh.blendShapeCount; shape++)
            {
                SizeKey key = null;
                for (var sample = 0; sample < mesh.GetBlendShapeFrameCount(shape); sample++)
                {
                    mesh.GetBlendShapeFrameVertices(shape, sample, deltas, null, null);
                    var left = new List<int>();
                    var right = new List<int>();
                    float total = 0, chestMotion = 0, horizontal = 0, collapse = 0;
                    for (var i = 0; i < points.Length; i++)
                    {
                        deformed[i] = points[i];
                        if (!covered[i] || deltas[i].sqrMagnitude == 0f) continue;
                        var delta = frame.Point(source.transform.TransformPoint(deltas[i])) - localOrigin;
                        deformed[i] += delta;
                        var distance = delta.magnitude;
                        total += distance;
                        if (!anterior[i]) continue;
                        chestMotion += distance;
                        horizontal += new Vector2(delta.x, delta.z).magnitude;
                        if (frontRadius[i] + delta.z < frontRadius[i] * 0.15f) collapse += distance;
                        if (distance >= torsoHeight * 0.002f) (side[i] ? right : left).Add(i);
                    }
                    // Use displacement across the entire source surface to reject broadly driven keys.
                    // A pure vertical shift or collapse into the skeleton has a separate failure condition.
                    if (chestMotion <= WeldMeters || chestMotion <= total * 0.5f ||
                        horizontal < chestMotion * 0.10f || collapse > chestMotion * 0.35f) continue;

                    var priorPeak = Vector3.zero;
                    var nextPeak = Vector3.zero;
                    var sideCount = 0;
                    foreach (var vertices in new[] { left, right })
                    {
                        if (vertices.Count < 3) continue;
                        var indices = vertices.ToArray();
                        var prior = ForemostPatch(points, faces, indices);
                        var next = ForemostPatch(deformed, faces, indices);
                        if (prior.count < 3 || next.count < 3) continue;
                        priorPeak += prior.mean;
                        nextPeak += next.mean;
                        sideCount++;
                    }
                    if (sideCount == 0) continue;
                    priorPeak /= sideCount;
                    nextPeak /= sideCount;
                    var projection = nextPeak.z - priorPeak.z;
                    var tapeDelta = MeasureTape(deformed, faces, nextPeak.y, torso).tapeMeters -
                        MeasureTape(points, faces, priorPeak.y, torso).tapeMeters;
                    if (Mathf.Abs(projection) < torsoHeight * 0.006f &&
                        (!tapeDelta.HasValue || Mathf.Abs(tapeDelta.Value) < torsoHeight * 0.02f)) continue;
                    key = new SizeKey { name = mesh.GetBlendShapeName(shape), index = shape,
                        authoredFrameWeight = mesh.GetBlendShapeFrameWeight(shape, sample),
                        chestDisplacementShare = chestMotion / total, projectionDeltaMeters = projection,
                        tapeDeltaMeters = tapeDelta };
                }
                if (key != null) keys.Add(key);
            }
            return new SourceSizing { status = "measured", testedShapeCount = mesh.blendShapeCount, keys = keys.ToArray() };
        }

        private sealed class ChestSide
        {
            public string side { get; set; }
            public string status { get; set; }
            public int affectedVertexCount { get; set; }
            public object apex { get; set; }
            public object referenceApex { get; set; }
            public object lowerEdge { get; set; }
            public int apexPatchPointCount { get; set; }
            public int referenceApexPatchPointCount { get; set; }
            public float? projectionMeters { get; set; }
            public float? apexHeightDeltaFromReferenceMeters { get; set; }
            public float? apexAboveLowerEdgeMeters { get; set; }
            public object fullness { get; set; }
            internal Vector3 ApexPoint;
            internal Vector3 LowerPoint;
            internal bool FullnessMeasured;
        }

        private sealed class Frame
        {
            internal readonly Vector3 origin;
            internal readonly Vector3 right;
            internal readonly Vector3 up;
            internal readonly Vector3 front;
            internal readonly Animator avatar;

            internal Frame(Animator avatar, SkinnedMeshRenderer renderer, Vector3[] baked)
            {
                this.avatar = avatar;
                var root = avatar.transform;
                origin = root.position;
                up = root.up.normalized;
                var leftHip = avatar.GetBoneTransform(HumanBodyBones.LeftUpperLeg);
                var rightHip = avatar.GetBoneTransform(HumanBodyBones.RightUpperLeg);
                var hipsAxis = leftHip != null && rightHip != null ? rightHip.position - leftHip.position : root.right;
                right = Vector3.ProjectOnPlane(hipsAxis, up).normalized;
                if (right == Vector3.zero) right = root.right.normalized;
                front = Vector3.Cross(right, up).normalized;
                var foot = avatar.GetBoneTransform(HumanBodyBones.LeftFoot);
                var toes = avatar.GetBoneTransform(HumanBodyBones.LeftToes);
                var anatomicalForward = root.forward;
                if (foot != null)
                {
                    if (toes != null) anatomicalForward = toes.position - foot.position;
                    else
                    {
                        var footMask = SkinnedMeshRegionInspection.InfluencedVertices(renderer, avatar,
                            new[] { HumanBodyBones.LeftFoot });
                        var points = Enumerable.Range(0, baked.Length).Where(index => footMask[index])
                            .Select(index => renderer.transform.TransformPoint(baked[index])).Where(Finite).ToArray();
                        if (points.Length != 0)
                            anatomicalForward = points.Aggregate(Vector3.zero, (sum, point) => sum + point) /
                                points.Length - foot.position;
                    }
                }
                if (Vector3.Dot(front, anatomicalForward) < 0f) front = -front;
            }

            internal Vector3 Point(Vector3 world)
            {
                var delta = world - origin;
                return new Vector3(Vector3.Dot(delta, right), Vector3.Dot(delta, up), Vector3.Dot(delta, front));
            }

            internal Vector3[] MeshPoints(SkinnedMeshRenderer renderer, Vector3[] baked) =>
                baked.Select(point => Point(renderer.transform.TransformPoint(point))).ToArray();

            internal Vector3[] Torso() => TorsoChain(avatar, HumanBodyBones.Hips)
                .Select(bone => Point(bone.position)).OrderBy(point => point.y).ToArray();
        }

        internal static Result Measure(SkinnedMeshRenderer renderer, Animator animator, Vector3[] baked,
            SkinnedMeshRenderer reference, Animator referenceAvatar, Vector3[] referenceBaked,
            string[] names, string[] exclusiveNames, bool shapeApplicable, SkinnedMeshRegionInspection.SampleMeshes sample = null)
        {
            if (names.Any(string.IsNullOrWhiteSpace) || names.Distinct(StringComparer.Ordinal).Count() != names.Length)
                throw new ArgumentException("chestBlendshapeNames must contain distinct exact BlendShape names.");
            if (exclusiveNames.Distinct(StringComparer.Ordinal).Count() != exclusiveNames.Length ||
                exclusiveNames.Except(names, StringComparer.Ordinal).Any() || exclusiveNames.Length == 1)
                throw new ArgumentException("exclusiveChestBlendshapeNames must be an exact group of at least two measured chest names.");
            var mesh = renderer.sharedMesh;
            var referenceMesh = reference != null ? reference.sharedMesh : null;
            var indices = names.Select(mesh.GetBlendShapeIndex).ToArray();
            if (indices.Any(index => index < 0))
                throw new ArgumentException("Each chestBlendshapeNames value must exist on the current renderer.");
            var referenceIndices = names.Select(name => referenceMesh != null ? referenceMesh.GetBlendShapeIndex(name) : -1).ToArray();
            var weights = names.Select((name, index) => new
            {
                name,
                weight = renderer.GetBlendShapeWeight(indices[index]),
                referenceWeight = referenceIndices[index] < 0 ? (float?)null :
                    reference.GetBlendShapeWeight(referenceIndices[index])
            }).ToArray();
            var result = new Result
            {
                status = "incompatible_vertex_mapping",
                shapeStatus = shapeApplicable ? "unavailable" : "not_applicable",
                blendshapeWeights = weights,
                exclusiveBlendshapeNames = exclusiveNames,
                activeBlendshapeNames = weights.Where(item => item.weight > 0f && exclusiveNames.Contains(item.name))
                    .Select(item => item.name).ToArray()
            };
            if (reference == null || referenceBaked == null || baked.Length != referenceBaked.Length ||
                referenceIndices.Any(index => index < 0)) return result;

            var faces = TriangleIndices(mesh);
            if (!faces.SequenceEqual(TriangleIndices(referenceMesh)))
            {
                result.status = "reference_triangle_indices_differ";
                return result;
            }
            var frame = new Frame(animator, renderer, baked);
            var referenceFrame = new Frame(referenceAvatar, reference, referenceBaked);
            var torso = frame.Torso();
            var referenceTorso = referenceFrame.Torso();
            if (torso.Length == 0 || referenceTorso.Length != torso.Length ||
                torso.Where((point, index) => Vector3.Distance(point, referenceTorso[index]) > PoseToleranceMeters).Any())
            {
                result.status = "reference_torso_pose_mismatch";
                return result;
            }

            var points = frame.MeshPoints(renderer, baked);
            var baseline = referenceFrame.MeshPoints(reference, referenceBaked);
            var used = SkinnedMeshRegionInspection.TriangleVertexCoverage(mesh);
            var baselineUsed = SkinnedMeshRegionInspection.TriangleVertexCoverage(referenceMesh);
            var mask = SkinnedMeshRegionInspection.InfluencedVertices(renderer, TorsoChain(animator, HumanBodyBones.Spine).Contains);
            var affected = AffectedVertices(mesh, indices, mask).Where(index =>
                used[index] && baselineUsed[index] && Finite(points[index]) && Finite(baseline[index])).ToArray();
            result.FitIndices = affected;
            result.affectedVertexCount = affected.Length;
            if (affected.Length < 6)
            {
                result.status = "insufficient_affected_chest_surface";
                return result;
            }

            var midline = CenterAtHeight(referenceTorso, affected.Average(index => baseline[index].y)).x;
            var leftIndices = affected.Where(index => baseline[index].x < midline - WeldMeters).ToArray();
            var rightIndices = affected.Where(index => baseline[index].x > midline + WeldMeters).ToArray();
            var left = MeasureSide("left", points, baseline, faces, leftIndices, shapeApplicable);
            var right = MeasureSide("right", points, baseline, faces, rightIndices, shapeApplicable);
            result.sides = new { left, right };
            if (left.status != "measured" || right.status != "measured")
            {
                result.status = "insufficient_foremost_chest_patch";
                return result;
            }

            result.underbust = MeasureTape(points, faces, (left.LowerPoint.y + right.LowerPoint.y) * 0.5f, torso);
            result.bust = MeasureTape(points, faces, (left.ApexPoint.y + right.ApexPoint.y) * 0.5f, torso);
            result.bustMinusUnderbustMeters = result.bust.tapeMeters - result.underbust.tapeMeters;
            result.meanProjectionMeters = (left.projectionMeters + right.projectionMeters) * 0.5f;
            result.shapeStatus = !shapeApplicable ? "not_applicable" :
                left.FullnessMeasured && right.FullnessMeasured ? "measured" : "partial";
            if (shapeApplicable) result.apexLateralSeparationMeters = Mathf.Abs(left.ApexPoint.x - right.ApexPoint.x);
            result.status = result.bustMinusUnderbustMeters.HasValue ? "measured" : "missing_closed_torso_slice";
            var headMesh = AvatarServices.VisemeMesh?.Invoke(renderer);
            if (headMesh != null && headMesh.sharedMesh != null)
            {
                var head = headMesh == renderer ? points : frame.MeshPoints(headMesh, SkinnedMeshRegionInspection.BakeVertices(headMesh, sample: sample));
                var headUsed = headMesh == renderer ? used : SkinnedMeshRegionInspection.TriangleVertexCoverage(headMesh.sharedMesh);
                var bodyMin = points.Where((point, index) => used[index] && Finite(point))
                    .Select(point => point.y).DefaultIfEmpty(float.NaN).Min();
                var headMax = head.Where((point, index) => headUsed[index] && Finite(point))
                    .Select(point => point.y).DefaultIfEmpty(float.NaN).Max();
                if (Finite(bodyMin) && Finite(headMax) && headMax > bodyMin)
                {
                    result.modelHeightMeters = headMax - bodyMin;
                    result.modelHeightBasis = "Current baked body minimum to avatar descriptor face mesh maximum.";
                }
            }
            return result;
        }

        private static IEnumerable<int> AffectedVertices(Mesh mesh, int[] shapes, bool[] mask)
        {
            var selected = new bool[mesh.vertexCount];
            var deltas = new Vector3[mesh.vertexCount];
            foreach (var shape in shapes)
            {
                for (var frame = 0; frame < mesh.GetBlendShapeFrameCount(shape); frame++)
                {
                    mesh.GetBlendShapeFrameVertices(shape, frame, deltas, null, null);
                    for (var i = 0; i < mask.Length; i++)
                        if (mask[i] && deltas[i].sqrMagnitude > WeldMeters * WeldMeters) selected[i] = true;
                }
            }
            return Enumerable.Range(0, selected.Length).Where(index => selected[index]);
        }

        internal static int[] TriangleIndices(Mesh mesh)
        {
            var faces = new List<int>();
            SkinnedMeshRegionInspection.VisitTriangles(mesh, (a, b, c) =>
            {
                faces.Add(a);
                faces.Add(b);
                faces.Add(c);
            });
            return faces.ToArray();
        }

        private static ChestSide MeasureSide(string label, Vector3[] points, Vector3[] baseline, int[] faces,
            int[] indices, bool shapeApplicable)
        {
            var result = new ChestSide { side = label, affectedVertexCount = indices.Length, status = "insufficient_connected_patch" };
            if (indices.Length < 3) return result;
            var current = ForemostPatch(points, faces, indices);
            var prior = ForemostPatch(baseline, faces, indices);
            if (current.count < 3 || prior.count < 3) return result;
            var lower = indices.OrderBy(index => points[index].y).First();
            result.ApexPoint = current.mean;
            result.LowerPoint = points[lower];
            result.apex = PointPayload(current.mean);
            result.referenceApex = PointPayload(prior.mean);
            result.lowerEdge = PointPayload(result.LowerPoint);
            result.apexPatchPointCount = current.count;
            result.referenceApexPatchPointCount = prior.count;
            result.projectionMeters = current.mean.z - prior.mean.z;
            result.status = "measured";
            if (shapeApplicable)
            {
                result.apexHeightDeltaFromReferenceMeters = current.mean.y - prior.mean.y;
                result.apexAboveLowerEdgeMeters = current.mean.y - result.LowerPoint.y;
                var fullness = MeasureFullness(points, faces, indices, current.mean, result.LowerPoint.y);
                result.fullness = fullness;
                result.FullnessMeasured = fullness.status == "measured";
            }
            else result.fullness = new { status = "not_applicable" };
            return result;
        }

        internal static (Vector3 mean, int count) ForemostPatch(Vector3[] points, int[] faces, int[] indices)
        {
            var depth = indices.Max(index => points[index].z);
            var representatives = new Dictionary<(long, long, long), int>();
            var mapped = new Dictionary<int, int>();
            foreach (var index in indices.Where(index => points[index].z >= depth - ApexBandMeters))
            {
                var point = points[index];
                var key = (Weld(point.x), Weld(point.y), Weld(point.z));
                if (!representatives.TryGetValue(key, out var representative))
                    representatives[key] = representative = index;
                mapped[index] = representative;
            }
            var neighbors = representatives.Values.ToDictionary(point => point, _ => new HashSet<int>());
            for (var i = 0; i < faces.Length; i += 3)
            {
                Link(faces[i], faces[i + 1]);
                Link(faces[i + 1], faces[i + 2]);
                Link(faces[i + 2], faces[i]);
            }
            void Link(int a, int b)
            {
                if (!mapped.TryGetValue(a, out var first) || !mapped.TryGetValue(b, out var second) || first == second) return;
                neighbors[first].Add(second);
                neighbors[second].Add(first);
            }
            var visited = new HashSet<int>();
            var best = new List<int>();
            foreach (var index in indices.Where(index => points[index].z >= depth - WeldMeters))
            {
                var component = Component(mapped[index], neighbors, visited);
                if (component.Count > best.Count) best = component;
            }
            return best.Count == 0 ? (Vector3.zero, 0) :
                (best.Aggregate(Vector3.zero, (sum, index) => sum + points[index]) / best.Count, best.Count);
        }

        private static List<T> Component<T>(T start, Dictionary<T, HashSet<T>> neighbors, HashSet<T> visited)
        {
            var component = new List<T>();
            var queue = new Queue<T>();
            if (visited.Add(start)) queue.Enqueue(start);
            while (queue.Count != 0)
            {
                var item = queue.Dequeue();
                component.Add(item);
                foreach (var neighbor in neighbors[item])
                    if (visited.Add(neighbor)) queue.Enqueue(neighbor);
            }
            return component;
        }

        private static Vector2 CenterAtHeight(Vector3[] torso, float y)
        {
            if (y <= torso[0].y) return Project(torso[0], 1);
            for (var i = 1; i < torso.Length; i++)
            {
                if (torso[i].y < y) continue;
                return Project(Vector3.Lerp(torso[i - 1], torso[i], Mathf.InverseLerp(torso[i - 1].y, torso[i].y, y)), 1);
            }
            return Project(torso[torso.Length - 1], 1);
        }

        private static Tape MeasureTape(Vector3[] points, int[] faces, float height, Vector3[] torso)
        {
            var segments = PlaneSegments(points, faces, 1, height, null);
            var result = TapeForSection(segments, CenterAtHeight(torso, height));
            result.levelMeters = height;
            return result;
        }

        internal static Tape TapeForSection(IEnumerable<(Vector2 a, Vector2 b)> segments, Vector2 center)
        {
            var neighbors = new Dictionary<(long, long), HashSet<(long, long)>>();
            foreach (var (a, b) in segments)
            {
                var first = (Weld(a.x), Weld(a.y));
                var second = (Weld(b.x), Weld(b.y));
                if (first == second) continue;
                Add(first, second);
                Add(second, first);
            }
            void Add((long, long) from, (long, long) to)
            {
                if (!neighbors.TryGetValue(from, out var edges)) neighbors[from] = edges = new HashSet<(long, long)>();
                edges.Add(to);
            }
            Vector2 Expand((long x, long y) p) => new Vector2(p.x * WeldMeters, p.y * WeldMeters);
            var result = new Tape { status = "no_closed_torso_contour" };
            var visited = new HashSet<(long, long)>();
            var largestArea = 0f;
            foreach (var node in neighbors.Keys)
            {
                var component = Component(node, neighbors, visited);
                if (component.Count < 3 || component.Any(item => neighbors[item].Count % 2 != 0)) continue;
                var edges = component.SelectMany(from => neighbors[from].Where(to => from.CompareTo(to) < 0)
                    .Select(to => (a: Expand(from), b: Expand(to)))).ToArray();
                if (!Encloses(edges, center)) continue;
                var hull = ConvexHull(component.Select(Expand));
                if (hull.Count < 3) continue;
                var area = 0f;
                var perimeter = 0f;
                for (var i = 0; i < hull.Count; i++)
                {
                    var a = hull[i];
                    var b = hull[(i + 1) % hull.Count];
                    area += Cross(a, b);
                    perimeter += Vector2.Distance(a, b);
                }
                if (Mathf.Abs(area) <= largestArea) continue;
                largestArea = Mathf.Abs(area);
                result.status = "measured";
                result.tapeMeters = perimeter;
                result.skinContourMeters = edges.Sum(edge => Vector2.Distance(edge.a, edge.b));
            }
            return result;
        }

        private static bool Encloses((Vector2 a, Vector2 b)[] edges, Vector2 point)
        {
            var inside = false;
            foreach (var (a, b) in edges)
            {
                var edge = b - a;
                var offset = point - a;
                var fraction = Vector2.Dot(edge, offset) / edge.sqrMagnitude;
                if (fraction >= 0f && fraction <= 1f && (offset - fraction * edge).sqrMagnitude <= WeldMeters * WeldMeters)
                    return true;
                if ((a.y > point.y) != (b.y > point.y) &&
                    point.x < a.x + (b.x - a.x) * (point.y - a.y) / (b.y - a.y)) inside = !inside;
            }
            return inside;
        }

        private static List<Vector2> ConvexHull(IEnumerable<Vector2> points)
        {
            var ordered = points.OrderBy(point => point.x).ThenBy(point => point.y).ToArray();
            var hull = new List<Vector2>();
            void Add(Vector2 point, int floor)
            {
                while (hull.Count > floor && Cross(hull[hull.Count - 1] - hull[hull.Count - 2], point - hull[hull.Count - 1]) <= 0f)
                    hull.RemoveAt(hull.Count - 1);
                hull.Add(point);
            }
            foreach (var point in ordered) Add(point, 1);
            var floor = hull.Count;
            for (var i = ordered.Length - 2; i >= 0; i--) Add(ordered[i], floor);
            hull.RemoveAt(hull.Count - 1);
            return hull;
        }

        private sealed class Fullness
        {
            public string status { get; set; }
            public float? lowerMeanFullnessMeters { get; set; }
            public float? upperMeanFullnessMeters { get; set; }
            public string fuller { get; set; }
        }

        private static Fullness MeasureFullness(Vector3[] points, int[] faces, int[] indices, Vector3 apex, float lower)
        {
            var patch = new HashSet<int>(indices);
            var full = PlaneSegments(points, faces, 0, apex.x, null);
            var local = PlaneSegments(points, faces, 0, apex.x, patch);
            var upperBound = indices.Max(index => points[index].y);
            var upper = local.Where(segment =>
            {
                var center = (segment.a + segment.b) * 0.5f;
                return Mathf.Abs(center.y - ProfileFront(full, center.x)) <= WeldMeters * 2f;
            }).Select(segment => Mathf.Max(segment.a.x, segment.b.x)).DefaultIfEmpty(float.NaN).Max();
            upper = Mathf.Min(upper, upperBound);
            if (!Finite(upper) || lower + WeldMeters >= apex.y || apex.y >= upper - WeldMeters)
                return new Fullness { status = "missing_anterior_affected_profile" };
            var start = ProfileFront(full, lower);
            var end = ProfileFront(full, upper);
            if (!Finite(start) || !Finite(end)) return new Fullness { status = "missing_profile_endpoint" };
            var lowerMean = Thickness(lower, apex.y);
            var upperMean = Thickness(apex.y, upper);
            if (!Finite(lowerMean) || !Finite(upperMean)) return new Fullness { status = "missing_profile_samples" };
            return new Fullness
            {
                status = "measured", lowerMeanFullnessMeters = lowerMean, upperMeanFullnessMeters = upperMean,
                fuller = Mathf.Abs(upperMean - lowerMean) <= 0.0001f ? "about_equal" : upperMean > lowerMean ? "upper" : "lower"
            };

            float Thickness(float min, float max)
            {
                const int intervals = 100;
                var sum = 0f;
                for (var i = 0; i <= intervals; i++)
                {
                    var y = Mathf.Lerp(min, max, (float)i / intervals);
                    var front = ProfileFront(full, y);
                    if (!Finite(front)) return float.NaN;
                    var thickness = Mathf.Max(0f, front - Mathf.Lerp(start, end, (y - lower) / (upper - lower)));
                    sum += thickness * (i == 0 || i == intervals ? 0.5f : 1f);
                }
                return sum / intervals;
            }
        }

        private static float ProfileFront(List<(Vector2 a, Vector2 b)> segments, float height)
        {
            var result = float.NegativeInfinity;
            foreach (var (a, b) in segments)
            {
                if (Mathf.Abs(b.x - a.x) <= 0.00000001f ||
                    height < Mathf.Min(a.x, b.x) - WeldMeters || height > Mathf.Max(a.x, b.x) + WeldMeters) continue;
                result = Mathf.Max(result, Mathf.Lerp(a.y, b.y, (height - a.x) / (b.x - a.x)));
            }
            return result;
        }

        private static List<(Vector2 a, Vector2 b)> PlaneSegments(Vector3[] points, int[] faces, int axis, float level, HashSet<int> patch)
        {
            var result = new List<(Vector2 a, Vector2 b)>();
            // A double-precision positive limit disambiguates vertices exactly on a cut without moving the tape materially.
            var cut = (double)level + 0.000000001;
            for (var i = 0; i < faces.Length; i += 3)
            {
                var a = points[faces[i]];
                var b = points[faces[i + 1]];
                var c = points[faces[i + 2]];
                if (patch != null && !patch.Contains(faces[i]) && !patch.Contains(faces[i + 1]) && !patch.Contains(faces[i + 2])) continue;
                if (!Finite(a) || !Finite(b) || !Finite(c)) continue;
                var intersections = 0;
                var first = default(Vector2);
                var second = default(Vector2);
                Add(a, b);
                Add(b, c);
                Add(c, a);
                if (intersections == 2) result.Add((first, second));

                void Add(Vector3 start, Vector3 end)
                {
                    if ((start[axis] < cut) == (end[axis] < cut)) return;
                    var point = Vector3.Lerp(start, end, (float)((cut - start[axis]) / (end[axis] - start[axis])));
                    if (intersections++ == 0) first = Project(point, axis);
                    else second = Project(point, axis);
                }
            }
            return result;
        }

        private static Vector2 Project(Vector3 value, int axis) =>
            axis == 0 ? new Vector2(value.y, value.z) : new Vector2(value.x, value.z);
        private static long Weld(float coordinate) => (long)Math.Round((double)coordinate / WeldMeters);
        private static float Cross(Vector2 a, Vector2 b) => a.x * b.y - a.y * b.x;
        private static bool Finite(float value) => !float.IsNaN(value) && !float.IsInfinity(value);
        private static bool Finite(Vector3 value) => Finite(value.x) && Finite(value.y) && Finite(value.z);
        private static object PointPayload(Vector3 value) => new { x = value.x, y = value.y, z = value.z };
    }
}
