using System;
using System.Collections.Generic;
using System.Linq;
using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEngine;
using VRCForge.Editor;

namespace VRCForge.Tests.EditMode
{
    public sealed class SkinnedMeshRegionalGeometryEditModeTests
    {
        [TestCase(0, "incompatible_vertex_mapping", true, true)]
        [TestCase(0, "comparable", true, false)]
        [TestCase(17, "incompatible_vertex_mapping", false, true)]
        [TestCase(17, "comparable", false, false)]
        [TestCase(17, null, false, false)]
        public void MissingCoverageAndIncompatibleReferenceAreIndeterminate(int measuredVertexCount,
            string referenceComparisonStatus, bool unmeasurable, bool incompatible)
        {
            var findings = JArray.FromObject(SkinnedMeshRegionInspection.CoverageFindings(measuredVertexCount, referenceComparisonStatus));
            var codes = findings.Values<string>("code").ToArray();
            Assert.That(codes.Contains("regional_surface_unmeasurable"), Is.EqualTo(unmeasurable));
            Assert.That(codes.Contains("regional_reference_incompatible"), Is.EqualTo(incompatible));
            Assert.That(findings.Values<string>("severity"), Is.All.EqualTo("indeterminate"));
        }

        [Test]
        public void VerticesKeptByRemovedFacesOrDegenerateTrianglesAreNotSurface()
        {
            var mesh = new Mesh();
            try
            {
                mesh.vertices = new[] { Vector3.zero, Vector3.right, Vector3.up, Vector3.one, Vector3.forward };
                mesh.subMeshCount = 2;
                mesh.SetIndices(new[] { 0, 1, 2, 3, 3, 3 }, MeshTopology.Triangles, 0);
                mesh.SetIndices(new[] { 0, 4 }, MeshTopology.Lines, 1);

                CollectionAssert.AreEqual(new[] { true, true, true, false, false },
                    SkinnedMeshRegionInspection.TriangleVertexCoverage(mesh));
                mesh.SetIndices(Array.Empty<int>(), MeshTopology.Triangles, 0);
                CollectionAssert.AreEqual(new[] { false, false, false, false, false },
                    SkinnedMeshRegionInspection.TriangleVertexCoverage(mesh));
            }
            finally
            {
                UnityEngine.Object.DestroyImmediate(mesh);
            }
        }

        [Test]
        public void SignedFootRangePreservesBothSidesAndDistinguishesContact()
        {
            var crossing = SkinnedMeshRegionInspection.HeightRange(new[] { -0.002f, 0.00003f, 0.004f });
            Assert.That(crossing.minimumMeters, Is.EqualTo(-0.002f).Within(0.000001f));
            Assert.That(crossing.maximumMeters, Is.EqualTo(0.004f).Within(0.000001f));
            Assert.That(crossing.belowPlaneCount, Is.EqualTo(1));
            Assert.That(crossing.onPlaneCount, Is.EqualTo(1));
            Assert.That(crossing.abovePlaneCount, Is.EqualTo(1));
            Assert.That(crossing.relation, Is.EqualTo("straddles_plane"));
            Assert.That(SkinnedMeshRegionInspection.HeightRange(new[] { 0.001f }).relation, Is.EqualTo("above_plane"));
            Assert.That(SkinnedMeshRegionInspection.HeightRange(new[] { -0.001f }).relation, Is.EqualTo("below_plane"));
            Assert.That(SkinnedMeshRegionInspection.HeightRange(Array.Empty<float>()).relation, Is.EqualTo("unavailable"));
        }

        [Test]
        public void ForemostChestPatchAveragesConnectedUniquePointsOnly()
        {
            var points = new[]
            {
                new Vector3(0f, 0f, 0.125f), new Vector3(0f, 0.007f, 0.123f),
                new Vector3(0.004f, 0f, 0.124f), new Vector3(0f, 0f, 0.125f),
                new Vector3(0.09f, 0.09f, 0.124f), new Vector3(0.08f, 0.09f, 0.123f),
                new Vector3(0.09f, 0.08f, 0.1225f)
            };
            var faces = new[] { 0, 1, 2, 3, 2, 1, 4, 5, 6 };
            var patch = SkinnedMeshChestMeasurement.ForemostPatch(points, faces, new[] { 0, 1, 2, 3, 4, 5, 6 });

            Assert.That(patch.count, Is.EqualTo(3));
            Assert.That(patch.mean.x, Is.EqualTo(0.004f / 3f).Within(0.000001f));
            Assert.That(patch.mean.y, Is.EqualTo(0.007f / 3f).Within(0.000001f));
            Assert.That(patch.mean.z, Is.EqualTo(0.124f).Within(0.000001f));
        }

        [Test]
        public void TapeWrapsAcrossCleavageAndExcludesAnUnconnectedArmLoop()
        {
            var torso = new[] { new Vector2(-2, -1), new Vector2(2, -1), new Vector2(2, 1),
                new Vector2(0, 0.1f), new Vector2(-2, 1) };
            var arm = new[] { new Vector2(3, -1), new Vector2(4, -1), new Vector2(4, 1), new Vector2(3, 1) };
            var both = new List<(Vector2, Vector2)>();
            foreach (var points in new[] { torso, arm })
                for (var i = 0; i < points.Length; i++) both.Add((points[i], points[(i + 1) % points.Length]));

            var tape = SkinnedMeshChestMeasurement.TapeForSection(both, Vector2.zero);
            Assert.That(tape.status, Is.EqualTo("measured"));
            Assert.That(tape.tapeMeters, Is.EqualTo(12f).Within(0.00001f));
            Assert.That(tape.skinContourMeters, Is.GreaterThan(tape.tapeMeters));
            both.RemoveAt(0);
            Assert.That(SkinnedMeshChestMeasurement.TapeForSection(both, Vector2.zero).status,
                Is.EqualTo("no_closed_torso_contour"));
        }

        [Test]
        public void OnlyMeasuredWeightsInTheDeclaredExclusiveGroupDetermineStacking()
        {
            var go = new GameObject("Chest");
            var mesh = new Mesh();
            try
            {
                mesh.vertices = new[] { Vector3.zero, Vector3.right, Vector3.up };
                mesh.triangles = new[] { 0, 1, 2 };
                foreach (var name in new[] { "size_a", "size_b", "independent" })
                    mesh.AddBlendShapeFrame(name, 1f, new[] { Vector3.forward, Vector3.forward, Vector3.forward }, null, null);
                var renderer = go.AddComponent<SkinnedMeshRenderer>();
                renderer.sharedMesh = mesh;
                renderer.SetBlendShapeWeight(0, 0.75f);
                renderer.SetBlendShapeWeight(2, 0.5f);
                var names = new[] { "size_a", "size_b", "independent" };
                var exclusive = new[] { "size_a", "size_b" };
                var single = SkinnedMeshChestMeasurement.Measure(renderer, null, null, null, null, null, names, exclusive, false);
                Assert.That(single.coActive, Is.False);
                Assert.That(single.shapeStatus, Is.EqualTo("not_applicable"));
                renderer.SetBlendShapeWeight(1, 0.25f);

                var stacked = SkinnedMeshChestMeasurement.Measure(renderer, null, null, null, null, null, names, exclusive, true);
                Assert.That(stacked.coActive, Is.True);
                CollectionAssert.AreEqual(exclusive, stacked.activeBlendshapeNames);
            }
            finally
            {
                UnityEngine.Object.DestroyImmediate(go);
                UnityEngine.Object.DestroyImmediate(mesh);
            }
        }
    }
}
