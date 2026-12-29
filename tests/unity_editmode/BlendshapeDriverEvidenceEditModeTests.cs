using System;
using System.Linq;
using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEditor;
using UnityEditor.Animations;
using UnityEngine;
using VRCForge.Core.MCP;
using VRCForge.Editor;
using Object = UnityEngine.Object;

namespace VRCForge.Tests.EditMode
{
    public sealed class BlendshapeDriverEvidenceEditModeTests
    {
        private static JObject Scan(GameObject root, params string[] paths)
        {
            var result = (VRCForgeToolResult)BlendshapeDriverScanner.HandleCommand(new JObject
            {
                ["avatarPath"] = root.name,
                ["rendererPaths"] = JArray.FromObject(paths.Select(path => root.name + "/" + path)),
                ["blendshapeNames"] = new JArray("Flex")
            });
            Assert.IsTrue(result.IsSuccessful, result.Message);
            return JObject.FromObject(result.Payload);
        }

        [Test]
        public void PrefabInstanceAndSharedClipRemainDistinctWithAnExactFilter()
        {
            var name = "DriverProbe" + Guid.NewGuid().ToString("N");
            var folder = "Assets/" + name;
            AssetDatabase.CreateFolder("Assets", name);
            var root = new GameObject(name);
            var mesh = new Mesh { vertices = new[] { Vector3.zero, Vector3.right, Vector3.up } };
            try
            {
                mesh.triangles = new[] { 0, 1, 2 };
                mesh.AddBlendShapeFrame("Flex", 100, new[] { Vector3.up, Vector3.zero, Vector3.zero }, null, null);
                AssetDatabase.CreateAsset(mesh, folder + "/Mesh.asset");
                var clip = new AnimationClip();
                foreach (var path in new[] { "Leaf", "Peer" })
                {
                    var child = new GameObject(path);
                    child.transform.SetParent(root.transform, false);
                    var renderer = child.AddComponent<SkinnedMeshRenderer>();
                    renderer.sharedMesh = mesh;
                    renderer.SetBlendShapeWeight(0, 37);
                    AnimationUtility.SetEditorCurve(clip, EditorCurveBinding.FloatCurve(path,
                        typeof(SkinnedMeshRenderer), "blendShape.Flex"), AnimationCurve.Linear(0, 4, 1, 23));
                }
                AssetDatabase.CreateAsset(clip, folder + "/Motion.anim");
                var controller = AnimatorController.CreateAnimatorControllerAtPath(folder + "/Control.controller");
                controller.AddParameter("Select", AnimatorControllerParameterType.Int);
                var machine = controller.layers[0].stateMachine;
                machine.AddState("Idle");
                var driven = machine.AddStateMachine("Nested").AddState("Driven");
                driven.motion = clip;
                machine.AddAnyStateTransition(driven).AddCondition(AnimatorConditionMode.Equals, 3, "Select");
                root.AddComponent<Animator>().runtimeAnimatorController = controller;
                var prefab = PrefabUtility.SaveAsPrefabAsset(root, folder + "/" + name + ".prefab");
                Object.DestroyImmediate(root);
                root = (GameObject)PrefabUtility.InstantiatePrefab(prefab);
                root.transform.Find("Leaf").GetComponent<SkinnedMeshRenderer>().SetBlendShapeWeight(0, 0);

                var receipt = Scan(root, "Leaf");
                var edit = receipt["defaultPose"];
                Assert.AreEqual(37, (float)edit["authorPrefabs"][0]["weights"][0]["currentWeight"]);
                Assert.AreEqual(0, (float)edit["weights"].Single()["currentWeight"]);
                Assert.IsEmpty((JArray)edit["nonZero"]);
                Assert.AreEqual(3, (int)edit["meshes"][0]["subMeshes"][0]["indexCount"]);
                Assert.IsFalse((bool)receipt["playPose"]["observed"]);
                Assert.IsFalse((bool)receipt["evidenceScope"]["buildVerified"]);
                var binding = receipt["fxClipDrivers"].Single();
                Assert.AreEqual("blendShape.Flex", (string)binding["propertyName"]);
                Assert.AreEqual(23, (float)binding["curveKeys"].Last()["value"]);
                var source = receipt["fxClipSources"][(int)binding["sourceIndex"]];
                Assert.AreEqual(folder + "/Control.controller", (string)source["controllerPath"]);
                var condition = source["incomingTransitions"].Single()["conditions"].Single();
                Assert.AreEqual("Select", (string)condition["parameter"]);
                Assert.AreEqual(3, (float)condition["threshold"]);
                Assert.IsTrue(source["sharedBindings"].Any(row => (string)row["objectPath"] == name + "/Peer"
                    && (string)row["propertyName"] == "blendShape.Flex" && (int?)row["componentIndex"] == 0));

                var partial = Scan(root, "Leaf", "peer");
                Assert.IsFalse((bool)partial["driverScanComplete"]);
                Assert.AreEqual(name + "/Leaf", (string)partial["defaultPose"]["weights"].Single()["rendererPath"]);
                Assert.IsTrue(partial["unreadableDriverSources"].Any(row => (string)row["path"] == name + "/peer"));
            }
            finally
            {
                if (root) Object.DestroyImmediate(root);
                if (mesh && !AssetDatabase.Contains(mesh)) Object.DestroyImmediate(mesh);
                AssetDatabase.DeleteAsset(folder);
            }
        }
    }
}
