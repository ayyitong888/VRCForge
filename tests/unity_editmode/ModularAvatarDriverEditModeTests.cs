using System;
using System.Linq;
using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.SceneManagement;
using VRC.SDK3.Avatars.Components;
using VRCForge.Core.MCP;
using VRCForge.Editor;

namespace VRCForge.Tests.EditMode
{
    public sealed class ModularAvatarDriverEditModeTests
    {
        private const string Prefix = "nadena.dev.modular_avatar.core.ModularAvatar";

        private static JObject Payload(object result)
        {
            var receipt = (VRCForgeToolResult)result;
            Assert.IsTrue(receipt.IsSuccessful, receipt.Message);
            return JObject.FromObject(receipt.Payload);
        }

        [Test]
        public void SyncUpdateReplacesAndClearsMappingsAndReportsDeclaredMeshDeletion()
        {
            var sync = AppDomain.CurrentDomain.GetAssemblies().Select(a => a.GetType(Prefix + "BlendshapeSync"))
                .FirstOrDefault(t => t != null);
            if (sync == null) Assert.Ignore("Modular Avatar is not installed.");
            var previous = SceneManager.GetActiveScene();
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Additive);
            SceneManager.SetActiveScene(scene);
            var path = AssetDatabase.GenerateUniqueAssetPath("Assets/SyncReadback.unity");
            var mesh = new Mesh();
            try
            {
                var root = new GameObject("SyncProbe" + Guid.NewGuid().ToString("N"));
                root.AddComponent<VRCAvatarDescriptor>();
                mesh.vertices = new[] { Vector3.zero, Vector3.up, Vector3.right };
                mesh.triangles = new[] { 0, 1, 2 };
                foreach (var name in new[] { "A", "B", "LocalA", "LocalB" })
                    mesh.AddBlendShapeFrame(name, 100, new[] { Vector3.up, Vector3.zero, Vector3.zero }, null, null);
                foreach (var name in new[] { "Body", "Shirt" })
                {
                    var child = new GameObject(name);
                    child.transform.SetParent(root.transform, false);
                    child.AddComponent<SkinnedMeshRenderer>().sharedMesh = mesh;
                }
                Assert.IsTrue(EditorSceneManager.SaveScene(scene, path));
                var args = new JObject { ["gameObjectPath"] = root.name + "/Shirt",
                    ["avatarPath"] = root.name, ["componentType"] = sync.FullName,
                    ["fields"] = JObject.Parse("{Bindings:[{ReferenceMesh:{referencePath:'Body'},Blendshape:'A',LocalBlendshape:'LocalA'}]}") };
                Payload(MAComponentWriter.HandleCommand(args));
                var component = root.transform.Find("Shirt").GetComponent(sync);
                using var serialized = new SerializedObject(component);
                var first = serialized.FindProperty("Bindings").GetArrayElementAtIndex(0);
                var remap = first.FindPropertyRelative("RemapCurve");
                if (remap != null)
                {
                    remap.animationCurveValue = AnimationCurve.Linear(0, 10, 100, 90);
                    first.FindPropertyRelative("RemapCurveIsValid").boolValue = true;
                    serialized.ApplyModifiedProperties();
                }
                Assert.IsTrue(EditorSceneManager.SaveScene(scene));
                JObject Scan() => Payload(BlendshapeDriverScanner.HandleCommand(new JObject { ["avatarPath"] = root.name }));
                JToken Shirt(JObject scan, string name) => scan["sameNamedShapeDriverCoverage"]["pairs"]
                    .Single(pair => (string)pair["blendshapeName"] == name)["secondRenderer"];
                var initial = Scan();
                var local = Shirt(initial, "LocalA");
                Assert.IsFalse((bool)local["driverEvidenceMissing"], "The local destination is driven even if its source has a different name.");
                Assert.AreEqual("A", (string)local["maBlendshapeSync"][0]["sourceBlendshapeName"]);
                Assert.IsTrue((bool)Shirt(initial, "A")["driverEvidenceMissing"], "A source name alone does not drive the garment shape.");
                if (remap != null) Assert.AreEqual(90, (float)local["maBlendshapeSync"][0]["remapKeys"][1]["value"]);
                ((Behaviour)component).enabled = false;
                Assert.IsTrue((bool)Shirt(Scan(), "LocalA")["driverEvidenceMissing"]);
                ((Behaviour)component).enabled = true;
                args["action"] = "update";
                args["componentIndex"] = 0;
                args["expectedComponentGlobalObjectId"] = GlobalObjectId.GetGlobalObjectIdSlow(component).ToString();
                args["fields"] = JObject.Parse("{Bindings:[{ReferenceMesh:{referencePath:'Body'},Blendshape:'B',LocalBlendshape:'LocalB'}]}");
                args["preview"] = true;
                Payload(MAComponentWriter.HandleCommand(args));
                serialized.Update();
                Assert.AreEqual(1, serialized.FindProperty("Bindings").arraySize);
                args["preview"] = false;
                Payload(MAComponentWriter.HandleCommand(args));
                var read = Payload(GetPropertyTool.HandleCommand(new JObject { ["gameObjectPath"] = args["gameObjectPath"],
                    ["componentType"] = sync.FullName, ["propertyPath"] = "Bindings", ["componentIndex"] = 0 }));
                var bindings = (JArray)read["propertyValue"];
                Assert.AreEqual(1, bindings.Count);
                Assert.AreEqual("LocalB", (string)bindings[0]["LocalBlendshape"]);
                Payload(MAComponentWriter.HandleCommand(new JObject { ["gameObjectPath"] = root.name,
                    ["avatarPath"] = root.name, ["componentType"] = Prefix + "ShapeChanger",
                    ["fields"] = JObject.Parse("{Shapes:[{Object:{referencePath:'Body'},ShapeName:'A',ChangeType:'Delete',Value:100}]}") }));
                var drivers = Scan();
                var deletion = drivers["maShapeChangers"][0];
                Assert.AreEqual("Delete", (string)deletion["changeAction"]);
                Assert.AreEqual("not_applicable", (string)deletion["targetWeightReadStatus"]);
                Assert.IsNull(deletion["targetWeight"]);
                Assert.IsTrue((bool)Shirt(drivers, "LocalA")["driverEvidenceMissing"]);
                Assert.IsFalse((bool)Shirt(drivers, "LocalB")["driverEvidenceMissing"]);
                args["fields"] = JObject.Parse("{Bindings:[]}");
                args["preview"] = true;
                Payload(MAComponentWriter.HandleCommand(args));
                serialized.Update();
                Assert.AreEqual(1, serialized.FindProperty("Bindings").arraySize);
                args["preview"] = false;
                Payload(MAComponentWriter.HandleCommand(args));
                serialized.Update();
                Assert.AreEqual(0, serialized.FindProperty("Bindings").arraySize);
            }
            finally
            {
                SceneManager.SetActiveScene(previous);
                EditorSceneManager.CloseScene(scene, true);
                UnityEngine.Object.DestroyImmediate(mesh);
                AssetDatabase.DeleteAsset(path);
            }
        }
    }
}
