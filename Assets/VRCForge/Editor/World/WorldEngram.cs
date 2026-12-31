using System;
using Newtonsoft.Json.Linq;
using UnityEditor;
using System.Linq;
using UdonSharp;
using UdonSharpEditor;
using UnityEngine;
using VRC.SDKBase.Editor;
using VRC.Udon;
using Object = UnityEngine.Object;

namespace VRCForge.Editor
{
    internal static class WorldEngram
    {
        internal static void Read(Component component, JObject node)
        {
            var go = component.gameObject;
            var matrix = UpdateLayers.IsCollisionLayerMatrixSetup();
            node["collisionMatrixSetup"] = matrix;
            if (!matrix) EngramFacts.Issue(node, "collision_matrix_unconfigured", "");
            if (component is UdonBehaviour behaviour)
            {
                var source = behaviour.programSource;
                var key = EngramFacts.Key(behaviour);
                if (!source) EngramFacts.Issue(node, "missing_program_source", key);
                // SerializedProgramAsset's getter may create, save and import an asset.
                using var backing = new SerializedObject(behaviour);
                var asset = backing.FindProperty("serializedProgramAsset")?.objectReferenceValue as AbstractSerializedUdonProgramAsset;
                if (!asset && source)
                {
                    using var definition = new SerializedObject(source);
                    asset = definition.FindProperty("serializedUdonProgramAsset")?.objectReferenceValue as AbstractSerializedUdonProgramAsset;
                }
                if (!asset) { EngramFacts.Issue(node, "missing_serialized_program", key); return; }
                var symbols = asset.RetrieveProgram()?.SymbolTable;
                if (symbols == null || behaviour.publicVariables == null)
                {
                    EngramFacts.Issue(node, "unresolved_program", key);
                    return;
                }
                var proxy = go.GetComponents<UdonSharpBehaviour>()
                    .FirstOrDefault(p => p && UdonSharpEditorUtility.GetBackingUdonBehaviour(p) == behaviour);
                using var proxyFields = proxy ? new SerializedObject(proxy) : null;
                foreach (var name in symbols.GetExportedSymbols())
                {
                    EngramFacts.Edge(node, "symbol", behaviour, name);
                    var type = symbols.GetSymbolType(name);
                    if (type == null || !typeof(Object).IsAssignableFrom(type.IsArray ? type.GetElementType() : type)) continue;
                    var field = key + ":" + name;
                    var found = behaviour.publicVariables.TryGetVariableValue(name, out object value);
                    // In edit mode a proxy can own a reference that has not been applied to the VM table.
                    var property = proxyFields?.FindProperty(name);
                    if (property?.propertyType == SerializedPropertyType.ObjectReference)
                    {
                        if (property.objectReferenceValue)
                            EngramFacts.Edge(node, "udon_var_ref", property.objectReferenceValue, field);
                        else EngramFacts.Issue(node, property.objectReferenceInstanceIDValue == 0
                            ? "udon_var_unassigned" : "udon_var_unresolved", field);
                        if (!found || property.objectReferenceValue == value as Object) continue;
                        field += ":table";
                    }
                    if (!found)
                    {
                        EngramFacts.Issue(node, "udon_var_unresolved", field);
                        continue;
                    }
                    if (value is Array array)
                    {
                        for (var i = 0; i < array.Length; i++)
                            Record(node, field + "[" + i + "]", array.GetValue(i));
                    }
                    else if (value == null && (type == typeof(GameObject) || type == typeof(Transform) || type == typeof(UdonBehaviour)))
                        EngramFacts.Edge(node, "udon_var_implicit_self", behaviour, field);
                    else Record(node, field, value);
                }
            }
        }

        private static void Record(JObject node, string field, object value)
        {
            if (value is Object target && target) EngramFacts.Edge(node, "udon_var_ref", target, field);
            else EngramFacts.Issue(node, value == null ? "udon_var_unassigned" : "udon_var_unresolved", field);
        }
    }
}
