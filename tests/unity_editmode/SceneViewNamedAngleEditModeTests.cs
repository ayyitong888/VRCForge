using System.Reflection;
using NUnit.Framework;
using UnityEditor.SceneManagement;
using UnityEngine;
using VRCForge.Editor;

namespace VRCForge.Tests.EditMode
{
    public sealed class SceneViewNamedAngleEditModeTests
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

        private static Bounds AvatarBounds(out Quaternion baseRotation)
        {
            var resolve = typeof(SceneViewCaptureTool).GetMethod(
                "TryResolveCaptureTarget", BindingFlags.NonPublic | BindingFlags.Static);
            Assert.NotNull(resolve, "TryResolveCaptureTarget must stay reachable for the capture contract");
            var resolveArgs = new object[] { "CaptureAvatar", "avatar", null, null, null };
            Assert.IsTrue((bool)resolve.Invoke(null, resolveArgs), "Capture target must resolve");
            baseRotation = (Quaternion)resolveArgs[3];
            return (Bounds)resolveArgs[2];
        }

        private static Vector3 NamedAngleCameraPosition(string angle)
        {
            var bounds = AvatarBounds(out var baseRotation);
            var apply = typeof(SceneViewCaptureTool).GetMethod(
                "ApplyNamedAngle", BindingFlags.NonPublic | BindingFlags.Static);
            Assert.NotNull(apply, "ApplyNamedAngle must stay reachable for the capture contract");
            var applyArgs = new object[] { angle, false, 0f, 0f, 0f };
            apply.Invoke(null, applyArgs);
            var rotation = baseRotation * Quaternion.Euler((float)applyArgs[2], (float)applyArgs[3], (float)applyArgs[4]);
            return bounds.center - rotation * Vector3.forward * 3f;
        }

        [Test]
        public void HiddenAlternativesDoNotWidenTheAvatarFrame()
        {
            var avatar = GameObject.CreatePrimitive(PrimitiveType.Capsule);
            avatar.name = "CaptureAvatar";
            var expected = avatar.GetComponent<Renderer>().bounds;
            foreach (var mode in new[] { "inactive", "disabled", "suppressed" })
            {
                var child = GameObject.CreatePrimitive(PrimitiveType.Cube);
                child.transform.SetParent(avatar.transform, false);
                child.transform.localPosition = Vector3.right * 12f;
                if (mode == "inactive") child.SetActive(false);
                else if (mode == "disabled") child.GetComponent<Renderer>().enabled = false;
                else child.GetComponent<Renderer>().forceRenderingOff = true;
            }
            var frame = AvatarBounds(out _);
            Debug.Log($"Hidden alternatives: center={frame.center}, size={frame.size}");
            Assert.AreEqual(expected, frame);
        }

        [Test]
        public void SkinnedAvatarUsesPosedGeometryInsteadOfExpandedCullingBounds()
        {
            var avatar = new GameObject("CaptureAvatar");
            var skin = avatar.AddComponent<SkinnedMeshRenderer>();
            var bone = new GameObject("Bone").transform;
            bone.SetParent(avatar.transform, false);
            var mesh = new Mesh();
            try
            {
                mesh.vertices = new[] { new Vector3(-0.5f, 0, 0), new Vector3(0.5f, 0, 0), new Vector3(0, 2, 0) };
                mesh.triangles = new[] { 0, 1, 2 };
                var weight = new BoneWeight { boneIndex0 = 0, weight0 = 1 };
                mesh.boneWeights = new[] { weight, weight, weight };
                mesh.bindposes = new[] { Matrix4x4.identity };
                skin.bones = new[] { bone };
                skin.rootBone = avatar.transform;
                skin.sharedMesh = mesh;
                skin.localBounds = new Bounds(Vector3.zero, Vector3.one * 12);
                bone.localPosition = Vector3.right;
                var frame = AvatarBounds(out _);
                Debug.Log($"Posed avatar: center={frame.center}, size={frame.size}");
                Assert.That(frame.size.y, Is.EqualTo(2f).Within(0.001f));
                Assert.That(frame.center.x, Is.EqualTo(1f).Within(0.001f));
                Assert.That(skin.localBounds.size.y, Is.EqualTo(12f));
            }
            finally { Object.DestroyImmediate(mesh); }
        }

        [Test]
        public void NamedSideAnglesCaptureTheAvatarOwnLeftAndRight()
        {
            var avatar = GameObject.CreatePrimitive(PrimitiveType.Cube);
            avatar.name = "CaptureAvatar";
            avatar.transform.position = Vector3.zero;
            avatar.transform.rotation = Quaternion.identity;

            // The avatar faces +Z, so its own right is +X and its own left is -X.
            Assert.Less(NamedAngleCameraPosition("side_left").x, 0f, "side_left must film the avatar's left side");
            Assert.Greater(NamedAngleCameraPosition("side_right").x, 0f, "side_right must film the avatar's right side");
            Assert.Greater(NamedAngleCameraPosition("front").z, 0f, "front must film the avatar's face");
            Assert.Less(NamedAngleCameraPosition("back").z, 0f, "back must film the avatar's back");
            Assert.Less(NamedAngleCameraPosition("bottom").y, 0f, "bottom must film from underneath");
        }
    }
}
