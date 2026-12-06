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

        private static Vector3 NamedAngleCameraPosition(string angle)
        {
            var resolve = typeof(SceneViewCaptureTool).GetMethod(
                "TryResolveCaptureTarget", BindingFlags.NonPublic | BindingFlags.Static);
            Assert.NotNull(resolve, "TryResolveCaptureTarget must stay reachable for the capture contract");
            var resolveArgs = new object[] { "CaptureAvatar", "avatar", null, null, null };
            Assert.IsTrue((bool)resolve.Invoke(null, resolveArgs), "Capture target must resolve");
            var bounds = (Bounds)resolveArgs[2];
            var baseRotation = (Quaternion)resolveArgs[3];

            var apply = typeof(SceneViewCaptureTool).GetMethod(
                "ApplyNamedAngle", BindingFlags.NonPublic | BindingFlags.Static);
            Assert.NotNull(apply, "ApplyNamedAngle must stay reachable for the capture contract");
            var applyArgs = new object[] { angle, false, 0f, 0f, 0f };
            apply.Invoke(null, applyArgs);
            var rotation = baseRotation * Quaternion.Euler((float)applyArgs[2], (float)applyArgs[3], (float)applyArgs[4]);
            return bounds.center - rotation * Vector3.forward * 3f;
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