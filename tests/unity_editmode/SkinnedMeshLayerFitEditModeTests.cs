using System.Collections.Generic;
using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEngine;
using VRCForge.Editor;

namespace VRCForge.Tests.EditMode
{
    public sealed class SkinnedMeshLayerFitEditModeTests
    {
        private readonly List<Object> objects = new();

        [TearDown]
        public void TearDown()
        {
            foreach (var item in objects)
                if (item != null) Object.DestroyImmediate(item);
            objects.Clear();
        }

        private Renderer Surface(string name, Vector3[] points, params int[] triangles)
        {
            var go = new GameObject(name);
            var mesh = new Mesh { vertices = points, triangles = triangles };
            mesh.RecalculateNormals();
            go.AddComponent<MeshFilter>().sharedMesh = mesh;
            objects.Add(go);
            objects.Add(mesh);
            return go.AddComponent<MeshRenderer>();
        }

        private Renderer Sheet(string name, float depth, float halfWidth)
        {
            var d = halfWidth;
            return Surface(name,
                new[] { new Vector3(-d, -d, depth), new Vector3(d, -d, depth), new Vector3(d, d, depth), new Vector3(-d, d, depth) },
                0, 1, 2, 0, 2, 3);
        }

        private static JObject Measure(Renderer inner, params Renderer[] outer) => JObject.FromObject(SkinnedMeshLayerFit.Measure(inner, outer));

        [TestCase(1f, 40f)]
        [TestCase(3f, 120f)]
        public void LimbDiameterUsesMedianRadialThicknessAndScalesWithAvatar(float scale, float expectedMm)
        {
            var radii = new List<float> { 0.025f * scale, 0.1f * scale, 0.015f * scale, 0.015f * scale };
            Assert.That(SkinnedMeshRegionInspection.LimbRestDiameterMm(radii), Is.EqualTo(expectedMm).Within(0.001f));
        }

        [TestCase(false)]
        [TestCase(true)]
        public void ParallelCoverReportsItsPositiveNormalGap(bool unreadable)
        {
            var inner = Sheet("Inner", 0, 0.015f);
            var outer = Sheet("Outer", 0.012f, 0.050f);
            var mesh = outer.GetComponent<MeshFilter>().sharedMesh;
            if (unreadable) mesh.UploadMeshData(true);
            var receipt = Measure(inner, outer);
            Assert.AreEqual(!unreadable, mesh.isReadable);
            var pair = receipt["activeLayerPairs"][0];
            Assert.AreEqual("clear_in_measured_scope", (string)receipt["status"]);
            Assert.AreEqual(4, (int)pair["confirmedClearCount"]);
            Assert.That((double)pair["gapMm"]["median"], Is.EqualTo(12).Within(0.01));
            Assert.AreEqual(0, (int)pair["indeterminateCount"]);
        }

        [Test]
        public void ProtrusionNeedsARealCrossingAndIsNotHiddenByTheNextOuterLayer()
        {
            var inner = Surface("Body",
                new[] { new Vector3(-0.01f, -0.01f, -0.005f), new Vector3(0.01f, -0.01f, 0.005f), new Vector3(0, 0.012f, 0.005f) },
                0, 1, 2);
            var dress = Sheet("Dress", 0, 0.050f);
            var apron = Sheet("Apron", 0.01f, 0.075f);
            var receipt = Measure(inner, dress, apron);
            var pairs = (JArray)receipt["activeLayerPairs"];
            var witness = pairs[0]["crossingWitnesses"][0];
            Assert.AreEqual("protrusion", (string)receipt["status"]);
            Assert.AreEqual("protrusion", (string)pairs[0]["status"]);
            Assert.AreEqual("clear_in_measured_scope", (string)pairs[1]["status"]);
            Assert.That((double)witness["normalDepthMm"], Is.EqualTo(5).Within(0.01));
            Assert.That((double)witness["intersectionMeters"]["z"], Is.EqualTo(0).Within(0.00001));
        }

        [Test]
        public void FullyOutsideWithoutCrossingIsUnknownRatherThanClearOrPenetration()
        {
            var inner = Sheet("Body", 0.005f, 0.015f);
            var outer = Sheet("Dress", 0, 0.050f);
            var pair = Measure(inner, outer)["activeLayerPairs"][0];
            Assert.AreEqual("indeterminate", (string)pair["status"]);
            Assert.AreEqual(4, (int)pair["indeterminateByReason"]["outward_projection_without_intersection"]);
            Assert.AreEqual(0, (int)pair["confirmedClearCount"]);
            Assert.AreEqual(0, (int)pair["confirmedProtrudingCount"]);
        }

        [Test]
        public void DisabledDeclaredLayerIsUnmeasuredAndCoverageIsStillCheckedAgainstItsActiveNeighbor()
        {
            var inner = Sheet("Body", 0, 0.015f);
            var bra = Sheet("Bra", 0.005f, 0.03f);
            bra.gameObject.SetActive(false);
            var dress = Sheet("Dress", 0.010f, 0.05f);
            var receipt = Measure(inner, bra, dress);
            var pairs = (JArray)receipt["activeLayerPairs"];
            var missing = (JArray)receipt["unmeasuredDeclaredPairs"];
            Assert.AreEqual("indeterminate", (string)receipt["status"]);
            Assert.AreEqual(1, pairs.Count);
            Assert.AreEqual("Body", (string)pairs[0]["innerPath"]);
            Assert.AreEqual("Dress", (string)pairs[0]["outerPath"]);
            Assert.AreEqual(2, missing.Count);
            Assert.AreEqual("not_tested", (string)missing[0]["status"]);
        }

        [Test]
        public void ForceRenderingOffLayerIsNotReportedAsMeasuredOrClear()
        {
            var inner = Sheet("Body", 0, 0.015f);
            var hidden = Sheet("Hidden", 0.012f, 0.05f);
            hidden.forceRenderingOff = true;

            var receipt = Measure(inner, hidden);
            Assert.AreEqual("indeterminate", (string)receipt["status"]);
            Assert.That(receipt["activeLayerPairs"], Is.Empty);
            Assert.AreEqual(1, ((JArray)receipt["unmeasuredDeclaredPairs"]).Count);
            Assert.AreEqual("not_tested", (string)receipt["unmeasuredDeclaredPairs"][0]["status"]);
        }

        [TestCase(1)]
        [TestCase(-1)]
        public void ShoeDirectionsFollowTheSuppliedUpAxis(int axis)
        {
            var inner = Surface("Skin",
                new[] { new Vector3(-0.01f, -0.01f, -0.005f), new Vector3(0.01f, -0.01f, 0.005f), new Vector3(0, 0.012f, 0.005f) },
                0, 1, 2);
            var shoe = Sheet("Shoe", 0, 0.050f);
            var receipt = JObject.FromObject(SkinnedMeshLayerFit.Measure(inner, new[] { shoe },
                compareEachOuterToInner: true, upDirection: axis * Vector3.forward));
            var pair = receipt["activeLayerPairs"][0];
            Assert.That((int)pair[axis > 0 ? "confirmedUpperProtrusionCount" : "confirmedLowerProtrusionCount"], Is.GreaterThan(0));
            Assert.AreEqual(0, (int)pair[axis > 0 ? "confirmedLowerProtrusionCount" : "confirmedUpperProtrusionCount"]);
        }
    }
}
