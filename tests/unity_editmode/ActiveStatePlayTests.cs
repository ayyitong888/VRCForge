using System.Collections;
using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEditor;
using UnityEngine;
using UnityEngine.TestTools;
using VRCForge.Core.MCP;
using VRCForge.Editor;

namespace VRCForge.Tests.EditMode
{
    public sealed class ActiveStatePlayTests
    {
        [UnityTest]
        public IEnumerator ActiveWritesRejectPlayBeforeMutation()
        {
            yield return new EnterPlayMode();
            var root = new GameObject("Milltina-FaceTracking[SD+SD]");
            var target = new GameObject("Milltina_cloth_bra");
            target.transform.SetParent(root.transform);
            target.SetActive(false);
            var item = new JObject { ["gameObjectPath"] = root.name + "/" + target.name, ["active"] = true };
            foreach (var args in new[] { item, new JObject { ["items"] = new JArray(item) } })
            {
                int group = Undo.GetCurrentGroup();
                var result = (VRCForgeToolResult)SetGameObjectActiveTool.HandleCommand(args);
                var receipt = JObject.FromObject(result.Payload);
                Debug.Log(result.Message + " " + receipt);
                Assert.That((string)receipt["status"], Is.EqualTo("not_executed"));
                Assert.That(result.ErrorCode, Is.EqualTo("edit_mode_required"));
                Assert.That((bool?)receipt["mutationStarted"], Is.False);
                Assert.That(target.activeSelf, Is.False);
                Assert.That(Undo.GetCurrentGroup(), Is.EqualTo(group));
            }
            item["preview"] = true;
            Assert.That(((VRCForgeToolResult)SetGameObjectActiveTool.HandleCommand(item)).IsSuccessful, Is.True);
            Assert.That(target.activeSelf, Is.False);
            yield return new ExitPlayMode();
        }

        [UnityTest]
        public IEnumerator PrefabAndBlendshapeWritesRejectPlayBeforeMutation()
        {
            yield return new EnterPlayMode();
            var root = new GameObject("Milltina-FaceTracking[SD+SD]");
            var adjustments = new JArray();
            var body = AddRenderer(root, "Milltina_body", adjustments, "Foot_heel", "Shrink_Foot");
            body.SetBlendShapeWeight(0, 100f);
            AddRenderer(root, "Outfit_UrbanGrace/Urban Grace_Top", adjustments, "(Wear bra)Breasts_Cow");
            var path = AssetDatabase.GenerateUniqueAssetPath("Assets/GestureManager.prefab");
            var source = new GameObject("GestureManager");
            PrefabUtility.SaveAsPrefabAsset(source, path);
            Object.DestroyImmediate(source);
            try
            {
                var args = new JObject { ["assetPath"] = path };
                var group = Undo.GetCurrentGroup();
                var prefab = (VRCForgeToolResult)InstantiatePrefabTool.HandleCommand(args);
                var shapes = (VRCForgeToolResult)BlendshapeApplier.HandleCommand(new JObject
                {
                    ["avatarPath"] = root.name, ["adjustments"] = adjustments, ["saveAssets"] = false
                });
                Debug.Log(JObject.FromObject(prefab));
                Debug.Log(JObject.FromObject(shapes));
                foreach (var result in new[] { prefab, shapes })
                {
                    Assert.That(result.ErrorCode, Is.EqualTo("edit_mode_required"));
                    Assert.That((bool?)JObject.FromObject(result.Payload)["mutationStarted"], Is.False);
                }
                Assert.That(Undo.GetCurrentGroup(), Is.EqualTo(group));
                Assert.That(GameObject.Find("GestureManager"), Is.Null);
                Assert.That(body.GetBlendShapeWeight(1), Is.Zero);
                args["preview"] = true;
                Assert.That(((VRCForgeToolResult)InstantiatePrefabTool.HandleCommand(args)).IsSuccessful, Is.True);
            }
            finally { AssetDatabase.DeleteAsset(path); }
            yield return new ExitPlayMode();
        }

        private static SkinnedMeshRenderer AddRenderer(GameObject root, string path, JArray adjustments, params string[] names)
        {
            var parent = root.transform;
            foreach (var part in path.Split('/'))
            {
                var child = new GameObject(part);
                child.transform.SetParent(parent);
                parent = child.transform;
            }
            var mesh = new Mesh { vertices = new[] { Vector3.zero, Vector3.right, Vector3.up } };
            foreach (var name in names)
            {
                mesh.AddBlendShapeFrame(name, 100f, new Vector3[3], null, null);
                adjustments.Add(new JObject
                {
                    ["rendererPath"] = root.name + "/" + path, ["blendshapeName"] = name, ["targetWeight"] = 100f
                });
            }
            var renderer = parent.gameObject.AddComponent<SkinnedMeshRenderer>();
            renderer.sharedMesh = mesh;
            return renderer;
        }
    }
}
