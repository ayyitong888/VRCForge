using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEngine;
using VRCForge.Core.MCP;
using VRCForge.Editor;

namespace VRCForge.Tests.EditMode
{
    public sealed class BlendshapeImpactEditModeTests
    {
        [TestCase(false, true, "bone weights")]
        [TestCase(true, false, "bind poses")]
        [TestCase(true, true, null)]
        public void ImpactRequiresSkinningEvidence(bool hasWeights, bool hasBindPoses, string missing)
        {
            var avatar = new GameObject("BlendshapeImpactEvidenceTest");
            var mesh = new Mesh();
            try
            {
                mesh.vertices = new[] { Vector3.right, Vector3.up, Vector3.forward };
                var deltas = new[] { 0.001f * Vector3.right, Vector3.zero, Vector3.zero };
                mesh.AddBlendShapeFrame("ObservedShape", 100f, deltas, null, null);
                if (hasBindPoses) mesh.bindposes = new[] { Matrix4x4.identity };
                if (hasWeights)
                {
                    var weight = new BoneWeight { boneIndex0 = 0, weight0 = 1f };
                    mesh.boneWeights = new[] { weight, weight, weight };
                }
                var renderer = avatar.AddComponent<SkinnedMeshRenderer>();
                renderer.sharedMesh = mesh;
                renderer.bones = new[] { avatar.transform };
                var result = (VRCForgeToolResult)BlendshapeImpactInspector.HandleCommand(new JObject
                {
                    ["avatarPath"] = avatar.name,
                    ["includeZeroShapes"] = true,
                });
                if (missing != null)
                {
                    Assert.IsFalse(result.IsSuccessful);
                    StringAssert.Contains(missing, result.Message);
                    return;
                }
                Assert.IsTrue(result.IsSuccessful, result.Message);
                var receipt = JObject.FromObject(result.Payload);
                Assert.AreEqual("micro_adjust", (string)receipt["analyses"][0]["effectKind"]);
                Assert.AreEqual(avatar.name, (string)receipt["analyses"][0]["affectedBones"][0]["bonePath"]);
                Assert.AreEqual(1, (int)receipt["analyses"][0]["affectedBones"][0]["vertexCount"]);
            }
            finally
            {
                Object.DestroyImmediate(avatar);
                Object.DestroyImmediate(mesh);
            }
        }
    }
}
