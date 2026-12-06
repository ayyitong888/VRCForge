using System.Linq;
using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEditor.SceneManagement;
using UnityEngine;
using VRCForge.Core.MCP;
using VRCForge.Editor;

namespace VRCForge.Tests.EditMode
{
    public sealed class SkinnedMeshRootBoneSafetyEditModeTests
    {
        [SetUp]
        public void SetUp()
        {
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
        }

        [TearDown]
        public void TearDown()
        {
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
        }

        private static GameObject BuildAvatar(string name, out Transform hips)
        {
            var root = new GameObject(name);
            var armature = new GameObject("Armature");
            armature.transform.SetParent(root.transform, false);
            hips = new GameObject("Hips").transform;
            hips.SetParent(armature.transform, false);
            return root;
        }

        private static SkinnedMeshRenderer BuildOutfit(GameObject parent, Transform bone)
        {
            var outfit = new GameObject("Outfit");
            outfit.transform.SetParent(parent.transform, false);
            var mesh = new Mesh { name = "OutfitMesh" };
            mesh.vertices = new[] { Vector3.zero, Vector3.right, Vector3.up };
            mesh.triangles = new[] { 0, 1, 2 };
            mesh.bindposes = new[] { Matrix4x4.identity };
            mesh.boneWeights = Enumerable.Repeat(new BoneWeight { boneIndex0 = 0, weight0 = 1f }, 3).ToArray();
            var renderer = outfit.AddComponent<SkinnedMeshRenderer>();
            renderer.sharedMesh = mesh;
            renderer.bones = new[] { bone };
            renderer.rootBone = bone;
            return renderer;
        }

        private static JObject InspectBones(string gameObjectPath)
        {
            var raw = InspectSkinnedMeshBoneUsageTool.HandleCommand(new JObject
            {
                ["gameObjectPath"] = gameObjectPath,
            });
            var result = raw as VRCForgeToolResult;
            Assert.NotNull(result, "Expected VRCForgeToolResult");
            Assert.IsTrue(result.IsSuccessful, $"Bone usage inspection failed: {result.ErrorCode} {result.Message}");
            return JObject.FromObject(result.Payload);
        }

        [Test]
        public void WeightedRemapIsUnsafeWhenRootBoneBelongsToAnotherHierarchy()
        {
            var target = BuildAvatar("TargetAvatar", out var targetHips);
            BuildAvatar("DonorAvatar", out var donorHips);
            BuildOutfit(target, donorHips);

            var cross = InspectBones("TargetAvatar/Outfit");
            var capability = (JObject)cross["capability"];
            Assert.IsFalse((bool)capability["rootBoneInRendererHierarchy"],
                "A root bone under a different scene root is not part of this renderer's hierarchy");
            Assert.IsFalse((bool)capability["safeForWeightedRemap"],
                "Unity moves the renderer bounds with rootBone, so a foreign skeleton must not read as safe");
            Assert.IsTrue((bool)capability["mixedChainClosure"],
                "Chain closure stays a factual statement about the rootBone chain");

            var renderer = target.GetComponentInChildren<SkinnedMeshRenderer>();
            renderer.bones = new[] { targetHips };
            renderer.rootBone = targetHips;
            var own = InspectBones("TargetAvatar/Outfit");
            var ownCapability = (JObject)own["capability"];
            Assert.IsTrue((bool)ownCapability["rootBoneInRendererHierarchy"]);
            Assert.IsTrue((bool)ownCapability["safeForWeightedRemap"],
                "An own-hierarchy root bone with resolved weights must stay remappable");
        }
    }
}