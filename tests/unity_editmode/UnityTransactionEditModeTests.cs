using System.IO;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using VRCForge.Core.MCP;
using VRCForge.Editor;

namespace VRCForge.Tests.EditMode
{
    public sealed class UnityTransactionEditModeTests
    {
        static JObject Preview(string steps) => Preview(JArray.Parse(steps));

        static JObject Preview(JArray steps)
        {
            var result = (VRCForgeToolResult)ExecuteTransactionTool.HandleCommand(new JObject
            {
                ["steps"] = steps,
                ["preview"] = true,
            });
            return JObject.FromObject(result.Payload);
        }

        static JObject Execute(JArray steps, JObject preview)
        {
            var result = (VRCForgeToolResult)ExecuteTransactionTool.HandleCommand(new JObject
            {
                ["steps"] = steps, ["preview"] = false, ["scope"] = preview["scope"],
            });
            return JObject.FromObject(result.Payload);
        }

        static JObject ComponentStep(string componentType, string target, string field, JToken value)
        {
            return new JObject
            {
                ["id"] = "custom", ["op"] = "component", ["args"] = new JObject
                {
                    ["target"] = target, ["type"] = componentType,
                    ["values"] = new JObject { [field] = value },
                },
            };
        }

        [TestCase(@"{id:'b',op:'component',args:{target:{'$ref':'a.object'},type:'Light',values:[]}}", "values object")]
        [TestCase(@"{id:'b',op:'component',args:{target:{'$ref':'later.object'},type:'Light'}}", "incompatible output")]
        [TestCase(@"{id:'b',op:'create',args:{name:'Child',parent:{'$ref':'a.object'}}},
                    {id:'p',op:'parent',args:{target:{'$ref':'a.object'},parent:{'$ref':'b.object'}}}", "cycle")]
        public void InvalidDependencyFailsBeforeSceneMutation(string tail, string message)
        {
            var result = Preview("[{id:'a',op:'create',args:{name:'Empty'}}," + tail + "]");
            Assert.IsFalse((bool)result["mutationStarted"]);
            StringAssert.Contains(message, (string)result["error"]);
        }

        [Test]
        public void EmptyObjectHasNoRendererAndPreviewDoesNotCreateThePlannedMaterial()
        {
            var path = AssetDatabase.GenerateUniqueAssetPath("Assets/TransactionPreview.mat");
            var result = Preview("[{id:'a',op:'create',args:{name:'Empty'}}," +
                "{id:'m',op:'material',args:{shader:'Standard',path:'" + path + "'}}," +
                "{id:'s',op:'slot',args:{target:{'$ref':'a.object'},material:{'$ref':'m.material'}}}]");
            StringAssert.Contains("renderer slot", (string)result["error"]);
            Assert.IsFalse(File.Exists(path) || File.Exists(path + ".meta"));
        }

        [TestCase(0, true)]
        [TestCase((int)(MaterialGlobalIlluminationFlags.BakedEmissive | MaterialGlobalIlluminationFlags.EmissiveIsBlack), true)]
        [TestCase(8, false)]
        public void MaterialPreviewAcceptsOnlyDefinedIlluminationBits(int flags, bool valid)
        {
            var path = AssetDatabase.GenerateUniqueAssetPath("Assets/TransactionFlags.mat");
            var result = Preview("[{id:'m',op:'material',args:{shader:'Standard',path:'" + path +
                "',values:{GlobalIlluminationFlags:" + flags + "}}}]");
            Assert.AreEqual(valid, (bool)result["ok"], result.ToString());
            if (valid) Assert.AreEqual(flags, (int)result["scope"]["diff"][0]["after"]["values"]["GlobalIlluminationFlags"]);
            else StringAssert.Contains("Invalid GlobalIlluminationFlags", (string)result["error"]);
        }

        [Test]
        public void ComponentSerializedValueFailureRollsBackAddAndValidValueReadsBack()
        {
            var path = AssetDatabase.GenerateUniqueAssetPath("Assets/TransactionComponent.unity");
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var root = new GameObject("TransactionRoot");
            try
            {
                Assert.IsTrue(EditorSceneManager.SaveScene(scene, path, false));
                var target = GlobalObjectId.GetGlobalObjectIdSlow(root).ToString();
                var componentType = typeof(SceneSerializedLeafTestComponent).FullName;
                var bad = new JArray { ComponentStep(componentType, target, "m_NotAField", 1) };
                var badPreview = Preview(bad);
                Assert.IsTrue((bool)badPreview["ok"], badPreview.ToString());
                Assert.AreEqual(0, root.GetComponents<SceneSerializedLeafTestComponent>().Length);
                var badPayload = Execute(bad, badPreview);
                Assert.IsFalse((bool)badPayload["ok"]);
                Assert.IsTrue((bool)badPayload["rolledBack"], badPayload.ToString());
                StringAssert.Contains("m_NotAField", (string)badPayload["error"]);
                Assert.AreEqual(0, root.GetComponents<SceneSerializedLeafTestComponent>().Length);

                var good = new JArray { ComponentStep(componentType, target, "count", 3) };
                var goodPreview = Preview(good);
                Assert.IsTrue((bool)goodPreview["ok"], goodPreview.ToString());
                Assert.AreEqual(0, root.GetComponents<SceneSerializedLeafTestComponent>().Length);
                var goodPayload = Execute(good, goodPreview);
                Assert.IsTrue((bool)goodPayload["ok"], goodPayload.ToString());
                Assert.AreEqual(3, root.GetComponent<SceneSerializedLeafTestComponent>().count);
                var field = (JObject)((JArray)goodPayload["fieldObservations"])[0];
                Assert.AreEqual(target, (string)field["objectId"]);
                Assert.AreEqual("component", (string)field["operation"]);
            }
            finally
            {
                EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
                AssetDatabase.DeleteAsset(path);
            }
        }

        [Test]
        public void MaterialPreviewUsesDeclaredShaderScalarTypes()
        {
            var path = AssetDatabase.GenerateUniqueAssetPath("Assets/TransactionScalars.mat");
            var material = new Material(Shader.Find("Standard"));
            AssetDatabase.CreateAsset(material, path);
            try
            {
                string floatName = null, rangeName = null, intName = null;
                for (var index = 0; index < material.shader.GetPropertyCount(); index++)
                {
                    switch (material.shader.GetPropertyType(index))
                    {
                        case UnityEngine.Rendering.ShaderPropertyType.Float: floatName ??= material.shader.GetPropertyName(index); break;
                        case UnityEngine.Rendering.ShaderPropertyType.Range: rangeName ??= material.shader.GetPropertyName(index); break;
                        case UnityEngine.Rendering.ShaderPropertyType.Int: intName ??= material.shader.GetPropertyName(index); break;
                    }
                }
                var values = new JObject();
                if (floatName != null) values["Float"] = new JObject { [floatName] = material.GetFloat(floatName) + 0.25f };
                if (rangeName != null)
                {
                    var limits = material.shader.GetPropertyRangeLimits(material.shader.FindPropertyIndex(rangeName));
                    values["Range"] = new JObject { [rangeName] = (limits.x + limits.y) * 0.5f };
                }
                if (intName != null) values["Int"] = new JObject { [intName] = material.GetInteger(intName) + 1 };
                Assert.Greater(values.Count, 0, "The fixture shader must expose a numeric property.");

                var steps = new JArray
                {
                    new JObject
                    {
                        ["id"] = "scalars", ["op"] = "surface", ["args"] = new JObject
                        {
                            ["path"] = path, ["values"] = values,
                        },
                    },
                };
                var preview = Preview(steps);
                Assert.IsTrue((bool)preview["ok"], preview.ToString());
                var payload = Execute(steps, preview);
                Assert.IsTrue((bool)payload["ok"], payload.ToString());
                if (floatName != null) Assert.AreEqual((float)values["Float"][floatName], material.GetFloat(floatName));
                if (rangeName != null) Assert.AreEqual((float)values["Range"][rangeName], material.GetFloat(rangeName));
                if (intName != null) Assert.AreEqual((int)values["Int"][intName], material.GetInteger(intName));
            }
            finally
            {
                AssetDatabase.DeleteAsset(path);
            }
        }

        [Test]
        public void ApprovedMaterialColorSurvivesJsonAndPersists()
        {
            var path = AssetDatabase.GenerateUniqueAssetPath("Assets/TransactionColor.mat");
            var material = new Material(Shader.Find("Standard")) { color = new Color(.2f, .4f, .8f, 1) };
            AssetDatabase.CreateAsset(material, path);
            try
            {
                var steps = "[{id:'paint',op:'surface',args:{path:'" + path +
                    "',values:{Color:{_Color:[1,0,0,1]}}}}]";
                var preview = Preview(steps);
                var original = File.ReadAllBytes(path);
                var approved = JObject.Parse(preview["scope"].ToString(Formatting.None));
                var result = (VRCForgeToolResult)ExecuteTransactionTool.HandleCommand(new JObject {
                    ["steps"] = JArray.Parse(steps), ["preview"] = false, ["scope"] = approved
                });
                Assert.IsTrue((bool)JObject.FromObject(result.Payload)["ok"], result.Payload.ToString());
                Assert.AreEqual(Color.red, material.color);
                CollectionAssert.AreNotEqual(original, File.ReadAllBytes(path));
            }
            finally { AssetDatabase.DeleteAsset(path); }
        }
    }
}
