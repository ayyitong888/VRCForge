// Run in the World Editor assembly with a compiled, bound proxy in a saved scene.
// The derived class and its base each declare one public and one [SerializeField]
// private int with the names below. Leave all four at their default zero.
using System;
using System.Linq;
using Newtonsoft.Json.Linq;
using UdonSharp;
using UdonSharpEditor;

namespace VRCForge.Editor
{
    internal static class UdonSceneFieldsReplay
    {
        internal static void Run(UdonSharpBehaviour proxy, UdonSharpProgramAsset program)
        {
            var variables = (JArray)UdonScene.Describe(proxy)["variables"];
            foreach (var name in new[] { "lamp", "levels", "inherited", "secret" })
            {
                var item = variables.Single(v => (string)v["variable"] == name);
                var result = Preview(name, (string)item["declaredType"]);
                if ((int)item["value"] != 0 || (int)result["before"] != 0 || (int)result["requested"] != 42)
                    throw new InvalidOperationException("Incorrect variable preview for " + name);
            }
            ExpectError("missing", "System.Int32", "not found");
            ExpectError("lamp", "System.String", "mismatch");

            JObject Preview(string name, string type)
            {
                var result = new JObject();
                var args = new JObject { ["variable"] = name, ["declaredType"] = type, ["value"] = 42 };
                UdonScene.Apply(args, result, proxy.gameObject, proxy, program, true, true);
                return result;
            }

            void ExpectError(string name, string type, string expected)
            {
                try { Preview(name, type); }
                catch (InvalidOperationException ex) when (ex.Message.Contains(expected)) { return; }
                throw new InvalidOperationException("Expected " + expected + " for " + name);
            }
        }
    }
}
