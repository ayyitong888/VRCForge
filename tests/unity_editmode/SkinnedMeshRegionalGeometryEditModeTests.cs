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

        [TestCase(40f, 0f, 20f)]
        [TestCase(40f, 0f, -20f)]
        [TestCase(30f, 80f, 45f)]
        [TestCase(30f, 80f, -15f)]
        [TestCase(30f, 80f, 110f)]
        [TestCase(-60f, 25f, -20f)]
        [TestCase(-60f, 25f, -80f)]
        [TestCase(-80f, -30f, -120f)]
        [TestCase(-80f, -30f, 16f)]
        public void SuspectFrameContributionMatchesNativeBakeInWorldMeters(float first, float second, float current)
        {
            var go = new GameObject("Pose");
            var mesh = new Mesh();
            Mesh neutralMesh = null;
            var baked = new Mesh();
            try
            {
                go.transform.localScale = new Vector3(2f, 0.5f, 1.3f);
                var jointA = new GameObject("Joint A").transform;
                jointA.SetParent(go.transform, false);
                jointA.localRotation = Quaternion.Euler(0f, 0f, 35f);
                jointA.localScale = new Vector3(1.4f, 1.7f, 0.8f);
                var jointB = new GameObject("Joint B").transform;
                jointB.SetParent(go.transform, false);
                jointB.localRotation = Quaternion.Euler(-40f, 0f, 0f);
                jointB.localPosition = new Vector3(-0.12f, 0.22f, 0.19f);
                var rest = new[] { new Vector3(0.1f, 0.2f, 0.3f), Vector3.right, Vector3.up };
                mesh.vertices = rest;
                mesh.triangles = new[] { 0, 1, 2 };
                mesh.bindposes = new[] { Matrix4x4.identity, Matrix4x4.identity };
                mesh.boneWeights = Enumerable.Repeat(new BoneWeight
                {
                    boneIndex0 = 0, weight0 = 0.75f, boneIndex1 = 1, weight1 = 0.25f
                }, rest.Length).ToArray();
                neutralMesh = UnityEngine.Object.Instantiate(mesh);
                mesh.AddBlendShapeFrame("Local", first, new[] { Vector3.right * 0.16f, Vector3.zero, Vector3.zero }, null, null);
                if (second != 0f)
                    mesh.AddBlendShapeFrame("Local", second, new[] { Vector3.up * 0.24f, Vector3.zero, Vector3.zero }, null, null);
                var renderer = go.AddComponent<SkinnedMeshRenderer>();
                renderer.rootBone = jointA;
                renderer.bones = new[] { jointA, jointB };
                renderer.quality = SkinQuality.Bone4;
                renderer.sharedMesh = neutralMesh;
                renderer.BakeMesh(baked, true);
                var neutral = baked.vertices[0];
                renderer.sharedMesh = mesh;
                renderer.SetBlendShapeWeight(0, current);
                renderer.BakeMesh(baked, true);
                var expected = renderer.transform.TransformVector(baked.vertices[0] - neutral).magnitude;

                var suspects = SkinnedMeshBlendshapeSuspects.Measure(renderer, new[] { 0, 1 }, true, true);

                Assert.That(expected, Is.GreaterThan(0f));
                Assert.That(suspects, Has.Length.EqualTo(1));
                Assert.That(suspects[0].currentWeight, Is.EqualTo(current));
                Assert.That(suspects[0].affectedVertexCount, Is.EqualTo(1));
                Assert.That(suspects[0].maximumDisplacementMeters, Is.EqualTo(expected).Within(0.00002));
                Assert.That(suspects[0].rmsDisplacementMeters, Is.EqualTo(expected / Math.Sqrt(2d)).Within(0.00002));
                Assert.That(renderer.GetBlendShapeWeight(0), Is.EqualTo(current));
            }
            finally
            {
                UnityEngine.Object.DestroyImmediate(go);
                UnityEngine.Object.DestroyImmediate(mesh);
                if (neutralMesh != null) UnityEngine.Object.DestroyImmediate(neutralMesh);
                UnityEngine.Object.DestroyImmediate(baked);
            }
        }

        [Test]
        public void SuspectsRankOnlyActiveLocalShapesAndHonorOptOut()
        {
            var go = new GameObject("Mesh");
            var mesh = new Mesh();
            try
            {
                mesh.vertices = new[] { Vector3.zero, Vector3.right, Vector3.up, Vector3.forward };
                mesh.triangles = new[] { 0, 1, 2 };
                for (var i = 1; i <= 7; i++)
                    mesh.AddBlendShapeFrame("Shape" + i, 10f,
                        new[] { Vector3.right * i, Vector3.zero, Vector3.zero, Vector3.zero }, null, null);
                mesh.AddBlendShapeFrame("Elsewhere", 10f, new[] { Vector3.zero, Vector3.zero, Vector3.right * 80f, Vector3.zero }, null, null);
                mesh.AddBlendShapeFrame("Unreferenced", 10f, new[] { Vector3.zero, Vector3.zero, Vector3.zero, Vector3.right * 80f }, null, null);
                mesh.AddBlendShapeFrame("Inactive", 10f, new[] { Vector3.right * 100f, Vector3.zero, Vector3.zero, Vector3.zero }, null, null);
                var renderer = go.AddComponent<SkinnedMeshRenderer>();
                renderer.sharedMesh = mesh;
                for (var index = 0; index < mesh.blendShapeCount - 1; index++) renderer.SetBlendShapeWeight(index, 10f);
                var scope = new[] { 0, 1 };

                var suspects = SkinnedMeshBlendshapeSuspects.Measure(renderer, scope, true, true);
                CollectionAssert.AreEqual(new[] { "Shape7", "Shape6", "Shape5", "Shape4", "Shape3" },
                    suspects.Select(item => item.name).ToArray());
                Assert.That(SkinnedMeshBlendshapeSuspects.Measure(renderer, scope, false, true), Is.Empty);
                Assert.That(SkinnedMeshBlendshapeSuspects.Measure(renderer, scope, true, false), Is.Empty);
                Assert.That(SkinnedMeshBlendshapeSuspects.Measure(renderer, Array.Empty<int>(), true, true), Is.Empty);
            }
            finally
            {
                UnityEngine.Object.DestroyImmediate(go);
                UnityEngine.Object.DestroyImmediate(mesh);
            }
        }
    }
}
