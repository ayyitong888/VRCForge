using System.Linq;
using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEditor;
using UnityEngine;
using UnityEngine.Rendering;
using VRCForge.Core.MCP;
using VRCForge.Editor;
using VRCForge.Editor.Generic;

namespace VRCForge.Tests.EditMode
{
    public sealed class PropertyReadDiagnosticsEditModeTests
    {
        [TestCase(-1, BlendMode.One, BlendMode.Zero, "Opaque")]
        [TestCase((int)RenderQueue.AlphaTest, BlendMode.One, BlendMode.Zero, "Cutout")]
        [TestCase((int)RenderQueue.Transparent, BlendMode.One, BlendMode.Zero, "Transparent")]
        [TestCase((int)RenderQueue.Geometry, BlendMode.SrcAlpha, BlendMode.OneMinusSrcAlpha, "Transparent")]
        [TestCase((int)RenderQueue.AlphaTest, BlendMode.One, BlendMode.OneMinusSrcAlpha, "Transparent")]
        public void MaterialScanAndPropertyReadAgreeOnRenderMode(int queue, BlendMode src, BlendMode dst, string expected)
        {
            var path = AssetDatabase.GenerateUniqueAssetPath("Assets/RenderModeFixture.mat");
            var go = new GameObject("RenderModeFixture");
            try
            {
                var material = new Material(Shader.Find("Standard"));
                AssetDatabase.CreateAsset(material, path);
                material.SetFloat("_SrcBlend", (float)src);
                material.SetFloat("_DstBlend", (float)dst);
                // Standard resets its render state on import. Exercise the live material after creation.
                material.renderQueue = queue;
                go.AddComponent<MeshRenderer>().sharedMaterial = material;
                var inventory = ShaderMaterialScanner.BuildPayload(go.name, includeTextures: false);
                Assert.AreEqual(expected, inventory.materials.Single().render_mode);
                var read = (VRCForgeToolResult)UnityMaterialPropertyInspect.HandleCommand(
                    new JObject { ["materialAssetPath"] = path, ["search"] = "_Color", ["limit"] = 1 });
                Assert.AreEqual(expected, (string)((JObject)read.Payload)["renderMode"]);
                var slots = (VRCForgeToolResult)GetPropertyTool.HandleCommand(new JObject {
                    ["gameObjectPath"] = go.name, ["componentType"] = "UnityEngine.MeshRenderer",
                    ["propertyPath"] = "sharedMaterials",
                });
                Assert.AreEqual(expected, (string)JObject.FromObject(slots.Payload)["propertyValue"][0]["renderMode"]);
            }
            finally
            {
                Object.DestroyImmediate(go);
                AssetDatabase.DeleteAsset(path);
            }
        }

        [TestCase("propertyPath")]
        [TestCase("serializedPropertyPath")]
        public void MissingTransformMemberReportsTheAttemptAndTheActualCause(string key)
        {
            var go = new GameObject("PropertyReadDiagnosticTarget");
            try
            {
                var request = new JObject
                {
                    ["gameObjectPath"] = go.name, ["componentType"] = "UnityEngine.Transform",
                    [key] = "m_LocalPosition",
                };
                var failure = ((VRCForgeToolResult)GetPropertyTool.HandleCommand(request)).ToStructuredContent();
                Debug.Log($"Property read {key}: {failure["code"]}, {failure["what"]}, {failure["why"]}");
                Assert.AreEqual("component_property_read_failed", (string)failure["code"]);
                StringAssert.Contains("m_LocalPosition", (string)failure["what"]);
                StringAssert.Contains("m_LocalPosition", (string)failure["why"]);
                Assert.IsNotEmpty((string)failure["next"]?["action"]);
                request.Remove(key);
                request["propertyPath"] = "localPosition";
                Assert.IsTrue(((VRCForgeToolResult)GetPropertyTool.HandleCommand(request)).IsSuccessful);
            }
            finally { Object.DestroyImmediate(go); }
        }
    }
}
