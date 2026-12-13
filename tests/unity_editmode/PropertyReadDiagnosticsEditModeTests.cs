using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEngine;
using VRCForge.Core.MCP;
using VRCForge.Editor;

namespace VRCForge.Tests.EditMode
{
    public sealed class PropertyReadDiagnosticsEditModeTests
    {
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
