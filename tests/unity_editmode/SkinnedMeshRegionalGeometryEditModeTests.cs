using System;
using System.Collections.Generic;
using System.Linq;
using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEngine;
using VRCForge.Core.MCP;
using VRCForge.Editor;

namespace VRCForge.Tests.EditMode
{
    public sealed class SkinnedMeshRegionalGeometryEditModeTests
    {
        private static void AssertUnmeasurable(VRCForgeToolResult result, int shared, int rest, int baked, int weights)
        {
            Assert.That(result.IsSuccessful, Is.False, "Misaligned geometry must not produce a measurement.");
            Assert.That(result.ErrorCode, Is.EqualTo("skinned_mesh_vertex_alignment_invalid"), result.Message);
            var details = JObject.FromObject(result.Payload);
            Assert.That((string)details["reason"], Is.EqualTo(weights == 0 ? "missing_bone_weights" : "vertex_count_mismatch"));
            Assert.That((int)details["sharedVertexCount"], Is.EqualTo(shared));
            Assert.That((int)details["restVertexCount"], Is.EqualTo(rest));
            Assert.That((int)details["bakedVertexCount"], Is.EqualTo(baked));
            Assert.That((int)details["boneWeightCount"], Is.EqualTo(weights));
            foreach (var key in new[] { "rest", "play", "world", "geometryFindings", "regionMeasuredVertexCount", "layerFit" })
                Assert.That(details[key], Is.Null, key);
        }

        [TestCase(6, 5)]
        [TestCase(6, 7)]
        [TestCase(5, 6)]
        public void VertexAlignmentRejectsShortOrLongInputsBeforeRegionalGeometry(int restCount, int bakedCount)
        {
            WithChestSource(renderer =>
            {
                var rest = renderer.sharedMesh.vertices;
                var baked = rest.ToArray();
                Array.Resize(ref rest, restCount);
                Array.Resize(ref baked, bakedCount);
                var result = SkinnedMeshRegionInspection.Measure(renderer, 0,
                    new InspectSkinnedMeshDeformationTool.InspectSkinnedMeshDeformationParameters
                    {
                        boneRegion = ComponentCrudCore.GetHierarchyPath(renderer.rootBone), measureChestShape = false, includeSuspectBlendshapes = false
                    }, rest, baked, null);
                AssertUnmeasurable(result, 6, restCount, bakedCount, 6);
            });
        }

        private static void WithUnweightedRenderer(Action<SkinnedMeshRenderer> test)
        {
            var go = new GameObject("UnweightedInspectionFixture");
            var mesh = new Mesh { vertices = new[] { Vector3.zero, Vector3.right, Vector3.up }, triangles = new[] { 0, 1, 2 } };
            try
            {
                var renderer = go.AddComponent<SkinnedMeshRenderer>();
                renderer.sharedMesh = mesh;
                Assert.That(mesh.GetBonesPerVertex().Length, Is.Zero);
                test(renderer);
            }
            finally
            {
                UnityEngine.Object.DestroyImmediate(go);
                UnityEngine.Object.DestroyImmediate(mesh);
            }
        }

        [Test]
        public void VertexAlignmentRejectsMissingWeightsWithoutReturningBounds()
        {
            WithUnweightedRenderer(renderer =>
            {
                var result = (VRCForgeToolResult)InspectSkinnedMeshDeformationTool.HandleCommand(
                    new JObject { ["gameObjectPath"] = ComponentCrudCore.GetHierarchyPath(renderer.transform) });
                AssertUnmeasurable(result, 3, 3, 3, 0);
            });
        }

        [Test]
        public void VertexAlignmentReleasesTemporaryMeshWhenSharedBakeThrows()
        {
            WithUnweightedRenderer(renderer =>
            {
                var meshes = Resources.FindObjectsOfTypeAll<Mesh>().Select(mesh => mesh.GetInstanceID()).ToArray();
                var error = Assert.Catch<InvalidOperationException>(() => SkinnedMeshRegionInspection.BakeVertices(renderer));
                Assert.That(error.Message, Does.Contain("missing_bone_weights"));
                Assert.That(error.Message, Does.Contain("shared=3, rest=3, baked=3, weights=0"));
                CollectionAssert.AreEquivalent(meshes, Resources.FindObjectsOfTypeAll<Mesh>().Select(mesh => mesh.GetInstanceID()));
            });
        }

        [Test]
        public void VertexAlignmentAcceptsAnUnreadableWeightedMeshWithoutChangingIt()
        {
            WithChestSource(renderer =>
            {
                var source = renderer.sharedMesh;
                source.UploadMeshData(true);
                var result = (VRCForgeToolResult)InspectSkinnedMeshDeformationTool.HandleCommand(
                    new JObject { ["gameObjectPath"] = ComponentCrudCore.GetHierarchyPath(renderer.transform) });
                Assert.That(result.IsSuccessful, Is.True, result.Message);
                var metrics = JObject.FromObject(result.Payload);
                Assert.That((int)metrics["rest"]["vertexCount"], Is.EqualTo(6));
                Assert.That((int)metrics["play"]["vertexCount"], Is.EqualTo(6));
                Assert.That(SkinnedMeshRegionInspection.BakeVertices(renderer), Has.Length.EqualTo(6));
                Assert.That(renderer.sharedMesh, Is.SameAs(source));
                Assert.That(source.isReadable, Is.False);
            });
        }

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

        [TestCase(UnityEngine.Rendering.IndexFormat.UInt16)]
        [TestCase(UnityEngine.Rendering.IndexFormat.UInt32)]
        public void UnreadableMeshTopologyPreservesBaseVertexAndSkipsNonTriangles(UnityEngine.Rendering.IndexFormat format)
        {
            var mesh = new Mesh { indexFormat = format };
            try
            {
                mesh.vertices = new[]
                {
                    Vector3.zero, Vector3.right, Vector3.up,
                    Vector3.one, Vector3.forward, new Vector3(1f, 1f, 1f)
                };
                mesh.subMeshCount = 2;
                mesh.SetIndices(new[] { 0, 1, 2 }, MeshTopology.Triangles, 0, false, 3);
                mesh.SetIndices(new[] { 0, 1 }, MeshTopology.Lines, 1, false);
                mesh.bounds = new Bounds(new Vector3(0.2f, 0.3f, 0.4f), new Vector3(2f, 3f, 4f));
                var originalBounds = mesh.bounds;
                var originalIndexCount = mesh.GetIndexCount(0);
                mesh.UploadMeshData(true);

                Assert.That(mesh.isReadable, Is.False);
                CollectionAssert.AreEqual(new[] { 3, 4, 5 }, SkinnedMeshChestMeasurement.TriangleIndices(mesh));
                Assert.AreEqual(Vector3.forward, SkinnedMeshRegionInspection.SourceVectors(mesh)[4]);
                Assert.IsEmpty(SkinnedMeshRegionInspection.SourceVectors(mesh, normals: true));
                CollectionAssert.AreEqual(new[] { false, false, false, true, true, true },
                    SkinnedMeshRegionInspection.TriangleVertexCoverage(mesh));

                Assert.That(mesh.isReadable, Is.False, "inspection must not re-enable CPU-readable mesh data");
                Assert.That(mesh.vertexCount, Is.EqualTo(6));
                Assert.That(mesh.subMeshCount, Is.EqualTo(2));
                Assert.That(mesh.GetIndexCount(0), Is.EqualTo(originalIndexCount));
                Assert.That(mesh.GetBaseVertex(0), Is.EqualTo(3));
                Assert.That(mesh.bounds.center, Is.EqualTo(originalBounds.center));
                Assert.That(mesh.bounds.size, Is.EqualTo(originalBounds.size));
            }
            finally
            {
                UnityEngine.Object.DestroyImmediate(mesh);
            }
        }

        [Test]
        public void CollapseReportsOnlyActiveWeightedSiblingSurfacesWithoutAssumingOcclusion()
        {
            WithChestSource(source =>
            {
                source.enabled = false;
                SkinnedMeshRenderer Sibling(string name)
                {
                    var skin = new GameObject(name).AddComponent<SkinnedMeshRenderer>();
                    skin.transform.SetParent(source.transform, false);
                    skin.rootBone = source.rootBone;
                    skin.bones = source.bones;
                    skin.sharedMesh = source.sharedMesh;
                    return skin;
                }
                var body = Sibling("Body");
                var visible = Sibling("A");
                Sibling("B").forceRenderingOff = true;
                Sibling("C").gameObject.SetActive(false);
                Sibling("D").bones = new[] { source.GetComponent<Animator>().GetBoneTransform(HumanBodyBones.Hips) };
                var flat = UnityEngine.Object.Instantiate(source.sharedMesh);
                try
                {
                    flat.vertices = new Vector3[flat.vertexCount];
                    Sibling("E").sharedMesh = flat;
                    var options = new InspectSkinnedMeshDeformationTool.InspectSkinnedMeshDeformationParameters
                    {
                        boneRegion = ComponentCrudCore.GetHierarchyPath(body.rootBone), includeSuspectBlendshapes = false
                    };
                    var rest = body.sharedMesh.vertices;
                    var baked = Enumerable.Repeat(body.rootBone.position, rest.Length).ToArray();
                    foreach (var enabled in new[] { true, false })
                    {
                        visible.enabled = enabled;
                        var result = SkinnedMeshRegionInspection.Measure(body, 0, options, rest, baked, null,
                            new SkinnedMeshRegionInspection.SampleMeshes());
                        Assert.That(result.IsSuccessful, Is.True, result.Message);
                        var payload = JObject.FromObject(result.Payload);
                        var finding = payload["geometryFindings"].Single(f => (string)f["code"] == "regional_vertices_collapsed");
                        Assert.That((string)finding["severity"], Is.EqualTo("indeterminate"));
                        Assert.That((string)finding["occlusionStatus"], Is.EqualTo("unconfirmed"));
                        Assert.That((int)finding["collapsedVertexCount"], Is.EqualTo(rest.Length));
                        var candidates = (JArray)finding["activeWeightedSurfaceCandidates"];
                        Assert.That(candidates.Count, Is.EqualTo(enabled ? 1 : 0));
                        if (enabled)
                        {
                            Assert.That((string)candidates[0]["path"], Is.EqualTo(ComponentCrudCore.GetHierarchyPath(visible.transform)));
                            Assert.That((int)candidates[0]["weightedTriangleCount"], Is.EqualTo(2));
                        }
                        Assert.That(payload["limbCoveringRendererPaths"]?.Type, Is.EqualTo(JTokenType.Null));
                    }
                }
                finally { UnityEngine.Object.DestroyImmediate(flat); }
            });
        }

        [Test]
        public void MeshCoverageAutoFindsVisibleWeightedCandidatesAndMeasuresThemAgainstOuterLayers()
        {
            WithChestSource(body =>
            {
                SkinnedMeshRenderer AddLayer(string name, bool forceOff = false)
                {
                    var go = new GameObject(name);
                    go.transform.SetParent(body.transform, false);
                    var layer = go.AddComponent<SkinnedMeshRenderer>();
                    layer.sharedMesh = body.sharedMesh;
                    layer.rootBone = body.rootBone;
                    layer.bones = body.bones;
                    layer.forceRenderingOff = forceOff;
                    return layer;
                }
                var retained = AddLayer("Candidate retained layer");
                var hidden = AddLayer("Hidden sibling", true);
                var outer = AddLayer("Outer layer");
                var result = SkinnedMeshRegionInspection.Measure(body, 0,
                    new InspectSkinnedMeshDeformationTool.InspectSkinnedMeshDeformationParameters
                    {
                        boneRegion = ComponentCrudCore.GetHierarchyPath(body.rootBone),
                        orderedLayerRendererPaths = new[] { ComponentCrudCore.GetHierarchyPath(outer.transform) },
                        includeSuspectBlendshapes = false
                    }, body.sharedMesh.vertices, body.sharedMesh.vertices, body.sharedMesh.normals);

                Assert.That(result.IsSuccessful, Is.True, result.Message);
                var payload = JObject.FromObject(result.Payload);
                var coverage = payload["meshCoverage"];
                Assert.That((string)coverage["schema"], Is.EqualTo("vrcforge.mesh_coverage.v1"));
                Assert.That(coverage["retainedPaths"].Values<string>(), Does.Contain(ComponentCrudCore.GetHierarchyPath(retained.transform)));
                Assert.That((bool)coverage["complete"], Is.True);
                Assert.That((int)coverage["expectedPairCount"], Is.EqualTo(3));
                Assert.That(((JArray)coverage["pairs"]).Count, Is.EqualTo(3));
                Assert.That(((JArray)coverage["pairs"]).Any(pair => (string)pair["relationship"]
                    == "candidate_retained_layer_to_outer"), Is.True);
                Assert.That(((JArray)coverage["excludedPaths"]).Any(item => (string)item["path"]
                    == ComponentCrudCore.GetHierarchyPath(hidden.transform) && (string)item["reason"] == "inactive_or_hidden"), Is.True);
                Assert.That(payload["blendshapeSyncCoverage"], Is.Not.Null);
            });
        }

        [Test]
        public void GeometryFindingsLocateCollapsedOrphanedAndRemovedSurfaceInWorldSpace()
        {
            WithChestSource(renderer =>
            {
                var mesh = renderer.sharedMesh;
                var chest = renderer.GetComponent<Animator>().GetBoneTransform(HumanBodyBones.Chest);
                var rest = new[]
                {
                    new Vector3(0.10f, 1.50f, 0.10f), new Vector3(0.14f, 1.50f, 0.10f), new Vector3(0.10f, 1.55f, 0.10f),
                    new Vector3(0.20f, 1.50f, 0.10f), new Vector3(0.24f, 1.50f, 0.10f), new Vector3(0.20f, 1.55f, 0.10f),
                };
                mesh.Clear();
                mesh.vertices = rest;
                mesh.triangles = new[] { 0, 1, 2, 3, 4, 5 };
                mesh.bindposes = new[] { chest.worldToLocalMatrix * renderer.localToWorldMatrix };
                mesh.boneWeights = Enumerable.Repeat(new BoneWeight { weight0 = 1f }, rest.Length).ToArray();
                renderer.bones = new[] { chest };
                renderer.rootBone = chest;
                var reference = UnityEngine.Object.Instantiate(renderer.gameObject);
                reference.name = "GeometryLocationReference";
                var referenceMesh = UnityEngine.Object.Instantiate(mesh);
                reference.GetComponent<SkinnedMeshRenderer>().sharedMesh = referenceMesh;
                try
                {
                    mesh.triangles = new[] { 0, 1, 2 };
                    var baked = rest.ToArray();
                    baked[0] = new Vector3(0f, 1.50f, 0f);
                    renderer.transform.position = new Vector3(3f, 2f, -4f);
                    var result = SkinnedMeshRegionInspection.Measure(renderer, 0,
                        new InspectSkinnedMeshDeformationTool.InspectSkinnedMeshDeformationParameters
                        {
                            boneRegion = ComponentCrudCore.GetHierarchyPath(chest), referenceGameObjectPath = reference.name, includeSuspectBlendshapes = false,
                        }, rest, baked, null);
                    Assert.That(result.IsSuccessful, Is.True, result.Message);
                    var findings = (JArray)JObject.FromObject(result.Payload)["geometryFindings"];
                    var collapsed = findings.Single(item => (string)item["code"] == "regional_vertices_collapsed")["locations"][0];
                    Assert.That((int)collapsed["vertexIndex"], Is.EqualTo(0));
                    AssertWorld(collapsed, renderer.localToWorldMatrix.MultiplyPoint3x4(baked[0]));
                    var orphaned = findings.Single(item => (string)item["code"] == "regional_vertices_orphaned")["locations"][0];
                    Assert.That((int)orphaned["vertexIndex"], Is.EqualTo(3));
                    AssertWorld(orphaned, renderer.localToWorldMatrix.MultiplyPoint3x4(baked[3]));
                    var removed = findings.Single(item => (string)item["code"] == "regional_triangles_removed")["locations"][0];
                    Assert.That(removed["vertexIndices"].Values<int>(), Is.EqualTo(new[] { 3, 4, 5 }));
                    AssertWorld(removed, renderer.localToWorldMatrix.MultiplyPoint3x4((baked[3] + baked[4] + baked[5]) / 3f));
                }
                finally
                {
                    UnityEngine.Object.DestroyImmediate(reference);
                    UnityEngine.Object.DestroyImmediate(referenceMesh);
                }
            });
        }

        private static void AssertWorld(JToken location, Vector3 expected)
        {
            Assert.That((float)location["worldMeters"]["x"], Is.EqualTo(expected.x).Within(0.00001f));
            Assert.That((float)location["worldMeters"]["y"], Is.EqualTo(expected.y).Within(0.00001f));
            Assert.That((float)location["worldMeters"]["z"], Is.EqualTo(expected.z).Within(0.00001f));
        }

        [TestCase(HumanBodyBones.LeftUpperArm, HumanBodyBones.LeftLowerArm, false)]
        [TestCase(HumanBodyBones.LeftUpperArm, HumanBodyBones.LeftLowerArm, true)]
        [TestCase(HumanBodyBones.LeftLowerArm, HumanBodyBones.LeftHand, false)]
        [TestCase(HumanBodyBones.LeftLowerArm, HumanBodyBones.LeftHand, true)]
        [TestCase(HumanBodyBones.LeftUpperLeg, HumanBodyBones.LeftLowerLeg, false)]
        [TestCase(HumanBodyBones.LeftUpperLeg, HumanBodyBones.LeftLowerLeg, true)]
        [TestCase(HumanBodyBones.LeftLowerLeg, HumanBodyBones.LeftFoot, false)]
        [TestCase(HumanBodyBones.LeftLowerLeg, HumanBodyBones.LeftFoot, true)]
        public void LimbFitIncludesAuxiliaryBonesUntilTheNextMappedBone(HumanBodyBones start,
            HumanBodyBones end, bool unreadableGarment)
        {
            var garmentMesh = new Mesh();
            try
            {
                WithChestSource(renderer =>
                {
                    var animator = renderer.GetComponent<Animator>();
                    var proximal = animator.GetBoneTransform(start);
                    var distal = animator.GetBoneTransform(end);
                    var auxiliary = new GameObject("Joint A").transform;
                    var nested = new GameObject("Joint B").transform;
                    var pastBoundary = new GameObject("LooksLikeTwist").transform;
                    auxiliary.SetParent(proximal, false);
                    nested.SetParent(auxiliary, false);
                    pastBoundary.SetParent(distal, false);

                    // One triangle per skin bone gives every candidate a distinct vertex index.
                    var bones = new[] { proximal, auxiliary, nested, distal, pastBoundary };
                    var axis = (distal.position - proximal.position).normalized;
                    var across = Vector3.Cross(axis, Vector3.forward).normalized;
                    var vertices = new List<Vector3>();
                    for (var i = 0; i < bones.Length; i++)
                    {
                        var corner = proximal.position + axis * (0.03f * (i + 1)) + across * 0.035f + Vector3.forward * 0.04f;
                        vertices.Add(corner);
                        vertices.Add(corner + axis * 0.008f);
                        vertices.Add(corner + across * 0.008f);
                    }
                    var mesh = renderer.sharedMesh;
                    mesh.Clear();
                    mesh.SetVertices(vertices);
                    mesh.triangles = Enumerable.Range(0, vertices.Count).ToArray();
                    mesh.bindposes = bones.Select(bone => bone.worldToLocalMatrix * renderer.localToWorldMatrix).ToArray();
                    mesh.boneWeights = Enumerable.Range(0, vertices.Count)
                        .Select(i => new BoneWeight { boneIndex0 = i / 3, weight0 = 1f }).ToArray();
                    mesh.RecalculateNormals();
                    renderer.bones = bones;
                    renderer.rootBone = proximal;

                    var cover = new GameObject("Cover").AddComponent<SkinnedMeshRenderer>();
                    cover.transform.SetParent(renderer.transform, false);
                    cover.bones = new[] { nested };
                    cover.rootBone = nested;
                    // No projections can reach this cloth, so each candidate is retained by ID in the unknown samples.
                    garmentMesh.vertices = vertices.Take(3).Select(point => point + 0.25f * Vector3.forward).ToArray();
                    garmentMesh.triangles = new[] { 0, 1, 2 };
                    garmentMesh.bindposes = new[] { nested.worldToLocalMatrix * cover.localToWorldMatrix };
                    garmentMesh.boneWeights = Enumerable.Repeat(new BoneWeight { weight0 = 1f }, 3).ToArray();
                    garmentMesh.RecalculateNormals();
                    cover.sharedMesh = garmentMesh;
                    if (unreadableGarment) garmentMesh.UploadMeshData(true);
                    var coverPath = ComponentCrudCore.GetHierarchyPath(cover.transform);

                    var result = SkinnedMeshRegionInspection.Measure(renderer, 0,
                        new InspectSkinnedMeshDeformationTool.InspectSkinnedMeshDeformationParameters
                        {
                            boneRegion = ComponentCrudCore.GetHierarchyPath(proximal), clothingRendererPaths = new[] { coverPath }, includeSuspectBlendshapes = false
                        }, mesh.vertices, mesh.vertices, mesh.normals);

                    Assert.That(result.IsSuccessful, Is.True, result.Message);
                    var payload = JObject.FromObject(result.Payload);
                    Assert.That((int)payload["regionMeasuredVertexCount"], Is.EqualTo(3));
                    Assert.That(payload["limbCoveringRendererPaths"].Values<string>(), Is.EqualTo(new[] { coverPath }));
                    var pair = payload["layerFit"]["activeLayerPairs"].Single();
                    Assert.That((int)pair["candidateVertexCount"], Is.EqualTo(9));
                    Assert.That(pair["indeterminateVertexSamples"]["no_oriented_cover"].Values<int>(),
                        Is.EqualTo(Enumerable.Range(0, 9)));
                    Assert.That((string)payload["limbFitSampleScope"], Does.Contain("before the next mapped bone"));
                });
            }
            finally { UnityEngine.Object.DestroyImmediate(garmentMesh); }
        }

        [Test]
        public void SignedFootRangePreservesBothSidesAndDistinguishesContact()
        {
            var crossing = SkinnedMeshFootMeasurement.HeightRange(new[] { -0.002f, 0.00003f, 0.004f });
            Assert.That(crossing.minimumMeters, Is.EqualTo(-0.002f).Within(0.000001f));
            Assert.That(crossing.maximumMeters, Is.EqualTo(0.004f).Within(0.000001f));
            Assert.That(crossing.belowPlaneCount, Is.EqualTo(1));
            Assert.That(crossing.onPlaneCount, Is.EqualTo(1));
            Assert.That(crossing.abovePlaneCount, Is.EqualTo(1));
            Assert.That(crossing.relation, Is.EqualTo("straddles_plane"));
            Assert.That(SkinnedMeshFootMeasurement.HeightRange(new[] { 0.001f }).relation, Is.EqualTo("above_plane"));
            Assert.That(SkinnedMeshFootMeasurement.HeightRange(new[] { -0.001f }).relation, Is.EqualTo("below_plane"));
            Assert.That(SkinnedMeshFootMeasurement.HeightRange(Array.Empty<float>()).relation, Is.EqualTo("unavailable"));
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

        [TestCase(0f, 0.04f, true, TestName = "ClassifierRecognizesForwardChestSizeChange")]
        [TestCase(0f, -0.12f, false, TestName = "ClassifierRejectsChestCollapseIntoSkeleton")]
        [TestCase(0.04f, 0f, false, TestName = "ClassifierRejectsPureChestLift")]
        public void ClassifierUsesDeformation(float up, float forward, bool isSizeKey)
        {
            WithChestSource(renderer =>
            {
                AddChestShape(renderer.sharedMesh, "ArbitraryShape", new Vector3(0, up, forward));

                var result = SkinnedMeshChestMeasurement.ClassifySourceSizeKeys(renderer, renderer.sharedMesh);

                Assert.That(result.status, Is.EqualTo("measured"));
                Assert.That(result.testedShapeCount, Is.EqualTo(1));
                Assert.That(result.keys.Length, Is.EqualTo(isSizeKey ? 1 : 0));
                if (!isSizeKey) return;
                Assert.That(result.keys[0].projectionDeltaMeters, Is.EqualTo(forward).Within(0.00001f));
                Assert.That(result.keys[0].chestDisplacementShare, Is.EqualTo(1f));
                Assert.That(renderer.GetBlendShapeWeight(0), Is.Zero);
            });
        }

        [Test]
        public void ClassifierKeepsTheSameGeometryAfterRenamingBlendShapes()
        {
            WithChestSource(renderer =>
            {
                var mesh = renderer.sharedMesh;
                AddChestShape(mesh, "Size", new Vector3(0, 0, 0.04f));
                AddChestShape(mesh, "Collapse", new Vector3(0, 0, -0.12f));
                AddChestShape(mesh, "Lift", new Vector3(0, 0.04f, 0));
                var original = SkinnedMeshChestMeasurement.ClassifySourceSizeKeys(renderer, mesh);

                var renamed = UnityEngine.Object.Instantiate(mesh);
                try
                {
                    renamed.ClearBlendShapes();
                    var deltas = new Vector3[mesh.vertexCount];
                    var names = new[] { "k17c", "s42b", "r31a" };
                    for (var i = 0; i < mesh.blendShapeCount; i++)
                    {
                        mesh.GetBlendShapeFrameVertices(i, 0, deltas, null, null);
                        renamed.AddBlendShapeFrame(names[i], mesh.GetBlendShapeFrameWeight(i, 0), deltas, null, null);
                    }

                    var result = SkinnedMeshChestMeasurement.ClassifySourceSizeKeys(renderer, renamed);

                    Assert.That(result.status, Is.EqualTo("measured"));
                    Assert.That(result.testedShapeCount, Is.EqualTo(3));
                    var before = original.keys.Single();
                    var after = result.keys.Single();
                    Assert.That(after.index, Is.EqualTo(before.index));
                    Assert.That(after.name, Is.EqualTo(names[before.index]));
                    Assert.That(after.name, Is.Not.EqualTo(before.name));
                    Assert.That(after.authoredFrameWeight, Is.EqualTo(before.authoredFrameWeight));
                    Assert.That(after.chestDisplacementShare, Is.EqualTo(before.chestDisplacementShare));
                    Assert.That(after.projectionDeltaMeters, Is.EqualTo(before.projectionDeltaMeters));
                    Assert.That(after.tapeDeltaMeters, Is.EqualTo(before.tapeDeltaMeters));
                }
                finally { UnityEngine.Object.DestroyImmediate(renamed); }
            });
        }

        private static void AddChestShape(Mesh mesh, string name, Vector3 delta) =>
            mesh.AddBlendShapeFrame(name, 80f, Enumerable.Repeat(delta, mesh.vertexCount).ToArray(), null, null);

        private static void WithChestSource(Action<SkinnedMeshRenderer> test)
        {
            var root = new GameObject("SyntheticHumanoid");
            var mesh = new Mesh();
            Avatar avatar = null;
            try
            {
                var humanBones = new List<HumanBone>();
                Transform Bone(Transform parent, string name, Vector3 position)
                {
                    var bone = new GameObject(name).transform;
                    bone.SetParent(parent, false);
                    bone.position = position;
                    humanBones.Add(new HumanBone
                    {
                        humanName = name, boneName = name, limit = new HumanLimit { useDefaultValues = true }
                    });
                    return bone;
                }

                var hips = Bone(root.transform, "Hips", Vector3.up);
                var spine = Bone(hips, "Spine", Vector3.up * 1.25f);
                var chest = Bone(spine, "Chest", Vector3.up * 1.45f);
                var neck = Bone(chest, "Neck", Vector3.up * 1.75f);
                Bone(neck, "Head", Vector3.up * 1.90f);
                foreach (var (side, x) in new[] { ("Left", -1f), ("Right", 1f) })
                {
                    var upperLeg = Bone(hips, side + "UpperLeg", new Vector3(x * 0.13f, 0.95f, 0));
                    var lowerLeg = Bone(upperLeg, side + "LowerLeg", new Vector3(x * 0.13f, 0.50f, 0));
                    var foot = Bone(lowerLeg, side + "Foot", new Vector3(x * 0.13f, 0.09f, 0));
                    Bone(foot, side + "Toes", new Vector3(x * 0.13f, 0.05f, 0.13f));
                    var upperArm = Bone(chest, side + "UpperArm", new Vector3(x * 0.22f, 1.62f, 0));
                    var lowerArm = Bone(upperArm, side + "LowerArm", new Vector3(x * 0.54f, 1.62f, 0));
                    Bone(lowerArm, side + "Hand", new Vector3(x * 0.78f, 1.62f, 0));
                }

                avatar = AvatarBuilder.BuildHumanAvatar(root, new HumanDescription
                {
                    human = humanBones.ToArray(),
                    skeleton = root.GetComponentsInChildren<Transform>().Select(bone => new SkeletonBone
                    {
                        name = bone.name, position = bone.localPosition,
                        rotation = bone.localRotation, scale = bone.localScale
                    }).ToArray()
                });
                Assert.That(avatar.isValid && avatar.isHuman, Is.True, "Synthetic T-pose must resolve as a Unity Humanoid.");
                root.AddComponent<Animator>().avatar = avatar;

                mesh.vertices = new[]
                {
                    new Vector3(-0.13f, 1.42f, 0.12f), new Vector3(-0.06f, 1.42f, 0.12f),
                    new Vector3(-0.10f, 1.50f, 0.12f), new Vector3(0.06f, 1.42f, 0.12f),
                    new Vector3(0.13f, 1.42f, 0.12f), new Vector3(0.10f, 1.50f, 0.12f)
                };
                mesh.triangles = new[] { 0, 1, 2, 3, 4, 5 };
                mesh.bindposes = new[] { chest.worldToLocalMatrix * root.transform.localToWorldMatrix };
                mesh.boneWeights = Enumerable.Repeat(new BoneWeight { boneIndex0 = 0, weight0 = 1f }, mesh.vertexCount).ToArray();
                var renderer = root.AddComponent<SkinnedMeshRenderer>();
                renderer.rootBone = chest;
                renderer.bones = new[] { chest };
                renderer.sharedMesh = mesh;
                test(renderer);
            }
            finally
            {
                UnityEngine.Object.DestroyImmediate(root);
                UnityEngine.Object.DestroyImmediate(mesh);
                if (avatar != null) UnityEngine.Object.DestroyImmediate(avatar);
            }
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

        [Test]
        public void GenericBlendshapeGroupIsCallableWithoutAnimatorAndKeepsNegativeWeightFacts()
        {
            var root = new GameObject("GenericBlendshapeRoot");
            var bone = new GameObject("GenericBone").transform;
            bone.SetParent(root.transform, false);
            var mesh = new Mesh();
            try
            {
                mesh.vertices = new[] { Vector3.zero, Vector3.right, Vector3.up };
                mesh.triangles = new[] { 0, 1, 2 };
                mesh.bindposes = new[] { bone.worldToLocalMatrix * root.transform.localToWorldMatrix };
                mesh.boneWeights = Enumerable.Repeat(new BoneWeight { boneIndex0 = 0, weight0 = 1f }, 3).ToArray();
                mesh.AddBlendShapeFrame("Fit", 100f, new[] { Vector3.forward, Vector3.forward, Vector3.forward }, null, null);
                var renderer = root.AddComponent<SkinnedMeshRenderer>();
                renderer.rootBone = bone;
                renderer.bones = new[] { bone };
                renderer.sharedMesh = mesh;
                renderer.SetBlendShapeWeight(0, -25f);

                var direct = SkinnedMeshGeometryPrimitives.MeasureBlendshapeGroup(renderer,
                    new[] { "Fit" }, Array.Empty<string>());
                var directJson = JObject.FromObject(direct);
                Assert.That((float)directJson["weights"][0]["weight"], Is.EqualTo(-25f));
                Assert.That(direct.mutuallyExclusiveGroupCoActive, Is.False);

                var result = (VRCForgeToolResult)InspectSkinnedMeshDeformationTool.HandleCommand(new JObject
                {
                    ["gameObjectPath"] = ComponentCrudCore.GetHierarchyPath(root.transform),
                    ["blendshapeNames"] = new JArray("Fit")
                });
                Assert.That(result.IsSuccessful, Is.True, result.Message);
                var payload = JObject.FromObject(result.Payload);
                Assert.That((float)payload["blendshapeGroup"]["weights"][0]["weight"], Is.EqualTo(-25f));
            }
            finally
            {
                UnityEngine.Object.DestroyImmediate(root);
                UnityEngine.Object.DestroyImmediate(mesh);
            }
        }

        [Test]
        public void GenericPlaneReadsNonHumanoidBoneRegionAndExactOuterRendererFacts()
        {
            var root = new GameObject("GenericPlaneRoot");
            var bone = new GameObject("RegionBone");
            var outer = new GameObject("OuterLayer");
            var bodyMesh = new Mesh { name = "GenericPlaneBody" };
            var outerMesh = new Mesh { name = "GenericPlaneOuter" };
            try
            {
                bone.transform.SetParent(root.transform, false);
                outer.transform.SetParent(root.transform, false);
                root.AddComponent<Animator>();

                bodyMesh.vertices = new[]
                {
                    new Vector3(-0.1f, -0.1f, 0f), new Vector3(0.1f, 0f, 0f), new Vector3(0f, 0.1f, 0f)
                };
                bodyMesh.triangles = new[] { 0, 1, 2 };
                bodyMesh.bindposes = new[] { bone.transform.worldToLocalMatrix * root.transform.localToWorldMatrix };
                bodyMesh.boneWeights = Enumerable.Repeat(new BoneWeight { boneIndex0 = 0, weight0 = 1f }, 3).ToArray();
                bodyMesh.RecalculateNormals();
                var body = root.AddComponent<SkinnedMeshRenderer>();
                body.rootBone = bone.transform;
                body.bones = new[] { bone.transform };
                body.sharedMesh = bodyMesh;

                outerMesh.vertices = new[]
                {
                    new Vector3(-0.2f, 0.2f, 0f), new Vector3(0.2f, 0.2f, 0f), new Vector3(0f, 0.4f, 0f)
                };
                outerMesh.triangles = new[] { 0, 1, 2 };
                outerMesh.RecalculateNormals();
                outer.AddComponent<MeshFilter>().sharedMesh = outerMesh;
                outer.AddComponent<MeshRenderer>();

                var bonePath = ComponentCrudCore.GetHierarchyPath(bone.transform);
                var outerPath = ComponentCrudCore.GetHierarchyPath(outer.transform);
                var result = (VRCForgeToolResult)InspectSkinnedMeshDeformationTool.HandleCommand(new JObject
                {
                    ["gameObjectPath"] = ComponentCrudCore.GetHierarchyPath(root.transform),
                    ["componentIndex"] = 0,
                    ["boneRegion"] = bonePath,
                    ["referencePlane"] = new JObject
                    {
                        ["point"] = new JObject { ["x"] = 0f, ["y"] = 0f, ["z"] = 0f },
                        ["normal"] = new JObject { ["x"] = 0f, ["y"] = 1f, ["z"] = 0f }
                    },
                    ["orderedLayerRendererPaths"] = new JArray(outerPath),
                    ["includeSuspectBlendshapes"] = false
                });

                Assert.That(result.IsSuccessful, Is.True, result.Message);
                var payload = JObject.FromObject(result.Payload);
                Assert.That((string)payload["regionPlaneGeometry"]["geometryKind"], Is.EqualTo("signed_region_plane"));
                var region = payload["regionPlaneGeometry"]["region"];
                Assert.That((int)region["sampleCount"], Is.EqualTo(3));
                Assert.That((int)region["negativeCount"], Is.EqualTo(1));
                Assert.That((int)region["zeroCount"], Is.EqualTo(1));
                Assert.That((int)region["positiveCount"], Is.EqualTo(1));
                Assert.That((float)region["minimumDistanceMeters"], Is.EqualTo(-0.1f).Within(0.00001f));
                Assert.That((float)region["maximumDistanceMeters"], Is.EqualTo(0.1f).Within(0.00001f));
                var outerFacts = payload["regionPlaneGeometry"]["outerRenderers"];
                Assert.That(outerFacts.Count(), Is.EqualTo(1));
                Assert.That((string)outerFacts[0]["rendererPath"], Is.EqualTo(outerPath));
                Assert.That((int)outerFacts[0]["sampleCount"], Is.EqualTo(3));
            }
            finally
            {
                UnityEngine.Object.DestroyImmediate(root);
                UnityEngine.Object.DestroyImmediate(bodyMesh);
                UnityEngine.Object.DestroyImmediate(outerMesh);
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

                Assert.That(renderer.sharedMesh, Is.SameAs(mesh));
                Assert.That(renderer.GetBlendShapeWeight(0), Is.EqualTo(current));
                if (expected == 0f)
                {
                    Assert.That(suspects, Is.Empty, "A clamped shape with no native displacement must not be ranked.");
                    return;
                }
                Assert.That(suspects, Has.Length.EqualTo(1));
                Assert.That(suspects[0].currentWeight, Is.EqualTo(current));
                Assert.That(suspects[0].affectedVertexCount, Is.EqualTo(1));
                Assert.That(suspects[0].maximumDisplacementMeters, Is.EqualTo(expected).Within(0.00002));
                Assert.That(suspects[0].rmsDisplacementMeters, Is.EqualTo(expected / Math.Sqrt(2d)).Within(0.00002));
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

        [Test]
        public void ChestRegionCoversSpineAndAuxiliaryBreastBonesWithoutFalseCollapse()
        {
            WithChestSource(renderer =>
            {
                var animator = renderer.GetComponent<Animator>();
                var spine = animator.GetBoneTransform(HumanBodyBones.Spine);
                var chest = animator.GetBoneTransform(HumanBodyBones.Chest);
                var breastL = new GameObject("Breast_L").transform;
                breastL.SetParent(chest, false);
                breastL.localPosition = new Vector3(-0.08f, 0.02f, 0.08f);

                // 1) Spine-only weighted mesh (Chest/UpperChest absent from renderer.bones).
                var mesh = renderer.sharedMesh;
                mesh.Clear();
                mesh.vertices = new[]
                {
                    new Vector3(-0.10f, 1.30f, 0.12f), new Vector3(0.10f, 1.30f, 0.12f), new Vector3(0.00f, 1.38f, 0.12f),
                };
                mesh.triangles = new[] { 0, 1, 2 };
                mesh.bindposes = new[] { spine.worldToLocalMatrix * renderer.localToWorldMatrix };
                mesh.boneWeights = Enumerable.Repeat(new BoneWeight { boneIndex0 = 0, weight0 = 1f }, 3).ToArray();
                renderer.bones = new[] { spine };
                renderer.rootBone = spine;

                var spineResult = SkinnedMeshRegionInspection.Measure(renderer, 0,
                    new InspectSkinnedMeshDeformationTool.InspectSkinnedMeshDeformationParameters
                    {
                        boneRegion = ComponentCrudCore.GetHierarchyPath(spine), measureChestShape = false, includeSuspectBlendshapes = false
                    }, mesh.vertices, mesh.vertices, null);
                Assert.That(spineResult.IsSuccessful, Is.True, spineResult.Message);
                var spinePayload = JObject.FromObject(spineResult.Payload);
                Assert.That((int)spinePayload["regionMeasuredVertexCount"], Is.EqualTo(3));
                CollectionAssert.Contains(spinePayload["matchedBoneNames"].Values<string>().ToArray(), "Spine");
                Assert.That((float)spinePayload["collapsedVertexRatio"], Is.EqualTo(0f));

                // 2) Auxiliary child bone (Breast_L) without Chest in renderer.bones; rigid chest rotation must not collapse.
                var auxVerts = new[]
                {
                    new Vector3(-0.10f, 1.46f, 0.14f), new Vector3(-0.06f, 1.46f, 0.14f), new Vector3(-0.08f, 1.50f, 0.14f),
                };
                mesh.Clear();
                mesh.vertices = auxVerts;
                mesh.triangles = new[] { 0, 1, 2 };
                mesh.bindposes = new[] { breastL.worldToLocalMatrix * renderer.localToWorldMatrix };
                mesh.boneWeights = Enumerable.Repeat(new BoneWeight { boneIndex0 = 0, weight0 = 1f }, 3).ToArray();
                renderer.bones = new[] { breastL };
                renderer.rootBone = breastL;

                chest.localRotation = Quaternion.Euler(15f, -20f, 0f);
                var bakedRigid = SkinnedMeshRegionInspection.BakeVertices(renderer, auxVerts);
                var auxResult = SkinnedMeshRegionInspection.Measure(renderer, 0,
                    new InspectSkinnedMeshDeformationTool.InspectSkinnedMeshDeformationParameters
                    {
                        boneRegion = ComponentCrudCore.GetHierarchyPath(chest), measureChestShape = false, includeSuspectBlendshapes = false
                    }, auxVerts, bakedRigid, null);
                Assert.That(auxResult.IsSuccessful, Is.True, auxResult.Message);
                var auxPayload = JObject.FromObject(auxResult.Payload);
                Assert.That((int)auxPayload["regionMeasuredVertexCount"], Is.EqualTo(3));
                Assert.That((float)auxPayload["collapsedVertexRatio"], Is.EqualTo(0f));
                CollectionAssert.AreEquivalent(new[] { "Breast_L" }, auxPayload["includedAuxiliaryBoneNames"].Values<string>().ToArray());

                // 3) Collapsed auxiliary vertices toward chest axis trigger regional_vertices_collapsed.
                chest.localRotation = Quaternion.identity;
                var collapsed = new[] { chest.position, chest.position, chest.position };
                var collapsedResult = SkinnedMeshRegionInspection.Measure(renderer, 0,
                    new InspectSkinnedMeshDeformationTool.InspectSkinnedMeshDeformationParameters
                    {
                        boneRegion = ComponentCrudCore.GetHierarchyPath(chest), measureChestShape = false, includeSuspectBlendshapes = false
                    }, auxVerts, collapsed, null);
                Assert.That(collapsedResult.IsSuccessful, Is.True, collapsedResult.Message);
                var findings = (JArray)JObject.FromObject(collapsedResult.Payload)["geometryFindings"];
                Assert.That(findings.Values<string>("code"), Does.Contain("regional_vertices_collapsed"));
            });
        }

        [Test]
        public void LimbRegionCoversNonHumanoidAuxiliaryDescendantBonesWhenParentIsOmitted()
        {
            WithChestSource(renderer =>
            {
                var animator = renderer.GetComponent<Animator>();
                var thigh = animator.GetBoneTransform(HumanBodyBones.LeftUpperLeg);
                var calf = animator.GetBoneTransform(HumanBodyBones.LeftLowerLeg);
                var skirtBone = new GameObject("Skirt_L").transform;
                skirtBone.SetParent(thigh, false);
                var kneeBone = new GameObject("Skirt_Knee").transform;
                kneeBone.SetParent(calf, false);

                var mesh = renderer.sharedMesh;
                mesh.Clear();
                mesh.vertices = new[]
                {
                    new Vector3(-0.16f, 0.80f, 0.06f), new Vector3(-0.14f, 0.80f, 0.08f), new Vector3(-0.15f, 0.72f, 0.07f),
                    new Vector3(-0.16f, 0.40f, 0.06f), new Vector3(-0.14f, 0.40f, 0.08f), new Vector3(-0.15f, 0.35f, 0.07f),
                };
                mesh.triangles = new[] { 0, 1, 2, 3, 4, 5 };
                mesh.bindposes = new[]
                {
                    skirtBone.worldToLocalMatrix * renderer.localToWorldMatrix,
                    kneeBone.worldToLocalMatrix * renderer.localToWorldMatrix,
                };
                mesh.boneWeights = new[]
                {
                    new BoneWeight { boneIndex0 = 0, weight0 = 1f },
                    new BoneWeight { boneIndex0 = 0, weight0 = 1f },
                    new BoneWeight { boneIndex0 = 0, weight0 = 1f },
                    new BoneWeight { boneIndex0 = 1, weight0 = 1f },
                    new BoneWeight { boneIndex0 = 1, weight0 = 1f },
                    new BoneWeight { boneIndex0 = 1, weight0 = 1f },
                };
                renderer.bones = new[] { skirtBone, kneeBone };
                renderer.rootBone = skirtBone;

                var result = SkinnedMeshRegionInspection.Measure(renderer, 0,
                    new InspectSkinnedMeshDeformationTool.InspectSkinnedMeshDeformationParameters
                    {
                        boneRegion = ComponentCrudCore.GetHierarchyPath(thigh), includeSuspectBlendshapes = false
                    }, mesh.vertices, mesh.vertices, null);
                Assert.That(result.IsSuccessful, Is.True, result.Message);
                var payload = JObject.FromObject(result.Payload);
                Assert.That((int)payload["regionMeasuredVertexCount"], Is.EqualTo(3));
                CollectionAssert.AreEquivalent(new[] { "Skirt_L" }, payload["includedAuxiliaryBoneNames"].Values<string>().ToArray());
            });
        }
    }
}
