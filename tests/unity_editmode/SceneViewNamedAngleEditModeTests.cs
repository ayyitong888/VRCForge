using System.IO;
using System.Reflection;
using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEditor.SceneManagement;
using UnityEngine;
using VRCForge.Core.MCP;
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
        public void ABlendshapeOnTheShoeCannotMoveTheFacePortrait()
        {
            var avatar = new GameObject("CaptureAvatar");
            var torso = GameObject.CreatePrimitive(PrimitiveType.Cube);
            torso.name = "MeshA";
            torso.transform.SetParent(avatar.transform);
            torso.transform.position = Vector3.up * .95f;
            torso.transform.localScale = new Vector3(.45f, 1.7f, .25f);
            var shoe = new GameObject("Shoe").AddComponent<SkinnedMeshRenderer>();
            shoe.transform.SetParent(avatar.transform);
            shoe.transform.position = Vector3.up * .06f;
            var mesh = Object.Instantiate(torso.GetComponent<MeshFilter>().sharedMesh);
            try
            {
                var vertices = mesh.vertices;
                var weights = new BoneWeight[vertices.Length];
                for (int i = 0; i < vertices.Length; i++)
                {
                    vertices[i] *= .1f;
                    weights[i] = new BoneWeight { boneIndex0 = 0, weight0 = 1f };
                }
                mesh.vertices = vertices;
                mesh.boneWeights = weights;
                mesh.bindposes = new[] { Matrix4x4.identity };
                mesh.RecalculateBounds();
                shoe.bones = new[] { shoe.transform };
                shoe.rootBone = shoe.transform;
                shoe.sharedMesh = mesh;
                var measure = typeof(SceneViewCaptureTool).GetMethod("MeasureSubject", BindingFlags.NonPublic | BindingFlags.Static);
                Bounds Face() => (Bounds)measure.Invoke(null, new object[] { avatar.transform, true, null, default(Bounds) });
                var control = Face();
                mesh.AddBlendShapeFrame("Clip", 100, new Vector3[vertices.Length], null, null);
                Assert.That(Face().center.y, Is.EqualTo(control.center.y).Within(.001f));
                Assert.That(control.center.y, Is.GreaterThan(1f));
            }
            finally { Object.DestroyImmediate(mesh); }
        }

        [UnityEngine.TestTools.UnityTest]
        public System.Collections.IEnumerator ActiveScreenCameraUsesTagAndVisibleLayers()
        {
            yield return new UnityEngine.TestTools.EnterPlayMode();
            var main = new GameObject("BuildCam").AddComponent<Camera>();
            main.tag = "MainCamera";
            var side = new GameObject("SideCam").AddComponent<Camera>();
            side.depth = 5;
            var ui = new GameObject("Overlay").AddComponent<Camera>();
            ui.depth = 10;
            ui.cullingMask = 1 << LayerMask.NameToLayer("UI");
            var resolve = typeof(SceneViewCaptureTool).GetMethod("ResolveActiveGameCamera", BindingFlags.NonPublic | BindingFlags.Static);
            Camera Selected() => (Camera)resolve.Invoke(null, null);
            Assert.AreEqual(main, Selected());
            var rt = RenderTexture.GetTemporary(128, 128);
            try
            {
                main.targetTexture = rt;
                Assert.AreEqual(side, Selected());
            }
            finally
            {
                main.targetTexture = null;
                RenderTexture.ReleaseTemporary(rt);
            }
            side.enabled = main.enabled = false;
            Assert.IsNull(Selected());
            yield return new UnityEngine.TestTools.ExitPlayMode();
        }

        [Test]
        public void CaptureRendersChangedBlendShapeBeforeTheNextEditorFrame()
        {
            var camera = new GameObject("Capture").AddComponent<Camera>();
            camera.enabled = false;
            camera.orthographic = true;
            camera.orthographicSize = 1;
            camera.transform.position = Vector3.back * 3;
            camera.clearFlags = CameraClearFlags.SolidColor;
            camera.backgroundColor = Color.black;
            var skin = new GameObject("Subject").AddComponent<SkinnedMeshRenderer>();
            var mesh = new Mesh();
            var material = new Material(Shader.Find("Unlit/Color"));
            var path = Path.GetTempFileName();
            try
            {
                mesh.vertices = new[] { Vector3.left, Vector3.up, Vector3.right };
                mesh.triangles = new[] { 0, 1, 2 };
                mesh.AddBlendShapeFrame("Shrink", 100,
                    new[] { Vector3.right, Vector3.zero, Vector3.left }, null, null);
                skin.sharedMesh = mesh;
                skin.sharedMaterial = material;
                var capture = typeof(SceneViewCaptureTool).GetMethod("CaptureCameraToPng",
                    BindingFlags.Static | BindingFlags.NonPublic);
                byte[] Render(float weight)
                {
                    skin.SetBlendShapeWeight(0, weight);
                    capture.Invoke(null, new object[] { camera, path, 128, 128 });
                    Assert.IsFalse(skin.forceMatrixRecalculationPerRender);
                    return File.ReadAllBytes(path);
                }

                var original = Render(0);
                CollectionAssert.AreNotEqual(original, Render(100));
                CollectionAssert.AreEqual(original, Render(0));
                CollectionAssert.AreEqual(original, Render(0));
            }
            finally
            {
                Object.DestroyImmediate(mesh);
                Object.DestroyImmediate(material);
                File.Delete(path);
            }
        }

        [Test]
        public void PortraitTriptychKeepsExtendedArmsInFullButFramesTheTorsoInUpper()
        {
            var avatar = new GameObject("Portrait");
            void Box(float x, float y, float width, float height)
            {
                var part = GameObject.CreatePrimitive(PrimitiveType.Cube);
                part.transform.SetParent(avatar.transform, false);
                part.transform.localPosition = new Vector3(x, y, 0);
                part.transform.localScale = new Vector3(width, height, .2f);
            }
            Box(0, .9f, .36f, 1.8f);
            Box(0, 1.85f, .42f, .3f);
            Box(-.6f, 1.5f, .9f, .12f);
            Box(.6f, 1.5f, .9f, .12f);
            var path = UnityEditor.AssetDatabase.GenerateUniqueAssetPath("Assets/Portrait.unity");
            JArray frames = null;
            try
            {
                Assert.IsTrue(EditorSceneManager.SaveScene(avatar.scene, path));
                var receipt = (VRCForgeToolResult)DiagnosticViews.HandleCommand(new JObject { ["avatarPath"] = avatar.name });
                Assert.IsTrue(receipt.IsSuccessful, receipt.Message);
                var result = (JObject)receipt.Payload;
                frames = (JArray)result["frames"];
                var full = frames[0]["camera"];
                var upper = frames[1]["camera"];
                var aspect = (float)result["width"] / (float)result["height"];
                var upperSize = (float)upper["orthographicSize"];
                var center = (float)upper["target"][1];
                Assert.That(upperSize, Is.LessThan(.75f * (float)full["orthographicSize"]));
                Assert.That(aspect, Is.InRange(.75f, .99f));
                Assert.That((float)full["orthographicSize"] * aspect, Is.GreaterThan(1.05f));
                Assert.That(upperSize * aspect, Is.GreaterThan(.21f));
                Assert.That(center + upperSize, Is.InRange(2f, 2.15f));
                Assert.That(center - upperSize, Is.InRange(.7f, 1f));
                foreach (var frame in frames) Assert.IsTrue((bool)frame["projectionVerified"]);
                Assert.AreEqual(JTokenType.Null, frames[2]["includesFeet"].Type);
                Assert.AreEqual("visible_geometry", (string)frames[2]["framingBasis"]);
            }
            finally
            {
                if (frames != null)
                    foreach (var frame in frames) File.Delete((string)frame["imagePath"]);
                EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
                UnityEditor.AssetDatabase.DeleteAsset(path);
            }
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

        private sealed class ActiveLifecycleProbe : MonoBehaviour
        {
            public int DisableCount;
            private void OnDisable() => DisableCount++;
        }

        [Test]
        public void TemporaryHideRendererPathsDisablesRendererWithoutDeactivatingGameObjectAndRestores()
        {
            var avatar = GameObject.CreatePrimitive(PrimitiveType.Capsule);
            avatar.name = "CaptureAvatar";
            var outfit = new GameObject("Outfit");
            outfit.transform.SetParent(avatar.transform, false);

            var jacket = GameObject.CreatePrimitive(PrimitiveType.Cube);
            jacket.name = "Jacket";
            jacket.transform.SetParent(outfit.transform, false);
            var jacketWatcher = jacket.AddComponent<ActiveLifecycleProbe>();
            var jacketRenderer = jacket.GetComponent<Renderer>();
            jacketRenderer.enabled = true;

            var hiddenByUser = GameObject.CreatePrimitive(PrimitiveType.Cube);
            hiddenByUser.name = "AlreadyDisabled";
            hiddenByUser.transform.SetParent(outfit.transform, false);
            var disabledRenderer = hiddenByUser.GetComponent<Renderer>();
            disabledRenderer.enabled = false;

            var outside = GameObject.CreatePrimitive(PrimitiveType.Cube);
            outside.name = "OutsideProp";

            var tempPng = Path.Combine(Path.GetTempPath(), $"vrcforge_hide_test_{System.Guid.NewGuid():N}.png");
            try
            {
                var result = (VRCForgeToolResult)SceneViewCaptureTool.HandleCommand(new JObject
                {
                    ["avatarPath"] = "CaptureAvatar",
                    ["angle"] = "front",
                    ["captureScope"] = "avatar",
                    ["captureMode"] = "scene_view",
                    ["outputPath"] = tempPng,
                    ["width"] = 256,
                    ["height"] = 256,
                    ["hideRendererPaths"] = new JArray
                    {
                        "CaptureAvatar/Outfit/Jacket",
                        "CaptureAvatar/Outfit/AlreadyDisabled",
                    },
                });
                Assert.IsTrue(result.IsSuccessful, result.Message);
                Assert.IsTrue(File.Exists(tempPng));

                Assert.IsTrue(jacket.activeSelf);
                Assert.IsTrue(jacketRenderer.enabled);
                Assert.IsFalse(disabledRenderer.enabled);
                Assert.AreEqual(0, jacketWatcher.DisableCount);

                var payload = JObject.FromObject(result.Payload);
                var receipt = payload["temporaryHiddenRenderers"] as JObject;
                Assert.NotNull(receipt);
                Assert.IsTrue(receipt.Value<bool>("allRestored"));
                Assert.IsTrue(receipt.Value<bool>("gameObjectsKeptActive"));
                Assert.IsTrue(receipt.Value<bool>("componentsUntouched"));
                Assert.IsFalse(receipt.Value<bool>("sceneDirtyChanged"));
                var rows = (JArray)receipt["renderers"];
                Assert.AreEqual(2, rows.Count);
                Assert.IsTrue(rows[0].Value<bool>("beforeEnabled"));
                Assert.IsFalse(rows[0].Value<bool>("duringCaptureEnabled"));
                Assert.IsTrue(rows[0].Value<bool>("afterEnabled"));
                Assert.IsTrue(rows[0].Value<bool>("activeSelfUnchanged"));
                Assert.IsFalse(rows[1].Value<bool>("beforeEnabled"));
                Assert.IsFalse(rows[1].Value<bool>("afterEnabled"));

                // Reject parent without Renderer before mutation and surface candidateRendererPaths.
                var noRenderer = (VRCForgeToolResult)SceneViewCaptureTool.HandleCommand(new JObject
                {
                    ["avatarPath"] = "CaptureAvatar",
                    ["angle"] = "front",
                    ["captureScope"] = "avatar",
                    ["captureMode"] = "scene_view",
                    ["outputPath"] = tempPng,
                    ["hideRendererPaths"] = new JArray { "CaptureAvatar/Outfit" },
                });
                Assert.IsFalse(noRenderer.IsSuccessful);
                Assert.AreEqual("capture_hide_renderer_missing", noRenderer.ErrorCode);

                // Reject outside avatar.
                var outsideRejected = (VRCForgeToolResult)SceneViewCaptureTool.HandleCommand(new JObject
                {
                    ["avatarPath"] = "CaptureAvatar",
                    ["angle"] = "front",
                    ["captureScope"] = "avatar",
                    ["captureMode"] = "scene_view",
                    ["outputPath"] = tempPng,
                    ["hideRendererPaths"] = new JArray { "OutsideProp" },
                });
                Assert.IsFalse(outsideRejected.IsSuccessful);
                Assert.AreEqual("capture_hide_renderer_outside_avatar", outsideRejected.ErrorCode);

                // Reject conflict with focusRendererPath.
                var conflict = (VRCForgeToolResult)SceneViewCaptureTool.HandleCommand(new JObject
                {
                    ["avatarPath"] = "CaptureAvatar",
                    ["angle"] = "front",
                    ["captureScope"] = "avatar",
                    ["captureMode"] = "scene_view",
                    ["outputPath"] = tempPng,
                    ["focusRendererPath"] = "CaptureAvatar/Outfit/Jacket",
                    ["hideRendererPaths"] = new JArray { "CaptureAvatar/Outfit/Jacket" },
                });
                Assert.IsFalse(conflict.IsSuccessful);
                Assert.AreEqual("capture_hide_renderer_conflict", conflict.ErrorCode);
            }
            finally
            {
                if (File.Exists(tempPng)) File.Delete(tempPng);
            }
        }
    }
}
