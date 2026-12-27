using System.IO;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEditor;
using UnityEngine;
using VRCForge.Core.MCP;
using VRCForge.Editor;

namespace VRCForge.Tests.EditMode
{
    public sealed class UnityTransactionEditModeTests
    {
        static JObject Preview(string steps)
        {
            var args = new JObject { ["steps"] = JArray.Parse(steps), ["preview"] = true };
            var result = (VRCForgeToolResult)ExecuteTransactionTool.HandleCommand(args);
            return JObject.FromObject(result.Payload);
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
