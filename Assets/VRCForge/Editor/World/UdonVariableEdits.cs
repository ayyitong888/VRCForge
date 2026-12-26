using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.SceneManagement;
using VRCForge.Core.MCP;
using Object = UnityEngine.Object;

namespace VRCForge.Editor
{
    using System.Reflection;
    using UdonSharp;
    using UdonSharpEditor;
    using VRC.Udon;
    using static UdonSource;

    internal static partial class UdonScene
    {
        internal static void Plan(UnityEditPlan plan, string op, JObject args)
        {
            if (op == "bind")
            {
                UnityEditPlan.Fields(args, "target", "scriptPath", "scriptGuid", "programGuid");
                var go = plan.Target<GameObject>(args["target"]);
                string path = UnityEditPlan.Text(args, "scriptPath");
                PathCheck(path);
                var programPath = AssetDatabase.GUIDToAssetPath(UnityEditPlan.Text(args, "programGuid"));
                var program = AssetDatabase.LoadAssetAtPath<UdonSharpProgramAsset>(programPath);
                Require(program && program.sourceCsScript && AssetDatabase.GetAssetPath(program.sourceCsScript) == path
                    && AssetDatabase.AssetPathToGUID(path) == UnityEditPlan.Text(args, "scriptGuid") && UdonDiagnostics.Current(program),
                    "Expected a matching current program.");
                var type = program.sourceCsScript.GetClass();
                Require(type != null && typeof(UdonSharpBehaviour).IsAssignableFrom(type), "Missing UdonSharp class.");
                plan.Unique("bind/" + args["target"] + "/" + type.FullName);
                UdonSharpBehaviour proxy = go() ? go().GetComponents(type).Cast<UdonSharpBehaviour>().SingleOrDefault() : null;
                if (proxy) Require(UdonSharpEditorUtility.GetBackingUdonBehaviour(proxy)?.programSource == program, "Existing binding differs.");
                else plan.AwaitBacking = true;
                plan.Before("binding", proxy ? Describe(proxy) : null);
                plan.Apply(() =>
                {
                    if (!proxy) proxy = UdonSharpUndo.AddComponent(go(), type);
                    Require(proxy && UdonSharpEditorUtility.GetBackingUdonBehaviour(proxy)?.programSource == program, "Backing setup failed.");
                    var backing = UdonSharpEditorUtility.GetBackingUdonBehaviour(proxy);
                    Undo.RegisterCompleteObjectUndo(backing, UnityEditPlan.Label);
                    if (program.behaviourSyncMode != BehaviourSyncMode.Any && program.behaviourSyncMode != BehaviourSyncMode.NoVariableSync)
                        backing.SyncMethod = (VRC.SDKBase.Networking.SyncType)Enum.Parse(
                            typeof(VRC.SDKBase.Networking.SyncType), program.behaviourSyncMode.ToString());
                    PrefabUtility.RecordPrefabInstancePropertyModifications(backing);
                    PrefabUtility.RecordPrefabInstancePropertyModifications(proxy);
                });
                plan.Output("behaviour", type, () => proxy);
                plan.Verify(() => Require(proxy && UdonSharpEditorUtility.GetBackingUdonBehaviour(proxy)?.programSource == program,
                    "Binding readback failed."));
                return;
            }
            UnityEditPlan.Fields(args, "target", "variables");
            var resolve = plan.Resolve(args["target"], typeof(UdonSharpBehaviour), out var proxyType);
            var current = (UdonSharpBehaviour)resolve();
            if (current)
            {
                var backing = UdonSharpEditorUtility.GetBackingUdonBehaviour(current);
                Require(backing && UdonDiagnostics.Current(backing.programSource as UdonSharpProgramAsset), "Program not current.");
            }
            var result = new JObject();
            var edit = PrepareVariables(args, result, current, proxyType, plan);
            plan.Before("variables", result["before"]);
            plan.Apply(() => edit((UdonSharpBehaviour)resolve()));

        }

        static Func<object> Input(JToken token, Type type, UnityEditPlan plan)
        {
            if (type.IsArray)
            {
                Require(token is JArray, "Expected an array.");
                var element = type.GetElementType();
                var items = token.Select(t => Input(t, element, plan)).ToArray();
                return () =>
                {
                    var array = Array.CreateInstance(element, items.Length);
                    for (int i = 0; i < items.Length; i++) array.SetValue(items[i](), i);
                    return array;
                };
            }
            if (plan != null && typeof(Object).IsAssignableFrom(type) && token?.Type != JTokenType.Null)
            {
                Require(token != null, "Missing object reference.");
                var get = plan.Resolve(token, type, out _);
                return () => get();
            }
            Require(type.IsPrimitive || type.IsEnum || type == typeof(string) || type == typeof(Vector2)
                || type == typeof(Vector3) || type == typeof(Vector4) || type == typeof(Quaternion)
                || type == typeof(Color) || typeof(Object).IsAssignableFrom(type), "Unsupported variable type: " + type);
            var value = ConvertInput(token, type);
            return () => value;
        }

        static void WriteValue(SerializedProperty property, object value)
        {
            Require(property != null && property.editable, "Variable is not editable.");
            if (value is Array array)
            {
                property.arraySize = array.Length;
                for (int i = 0; i < array.Length; i++) WriteValue(property.GetArrayElementAtIndex(i), array.GetValue(i));
            }
            else ComponentCrudCore.WriteSerializedPropertyValue(property, value);
        }

        static Action<UdonSharpBehaviour> PrepareVariables(JObject args, JObject result, UdonSharpBehaviour proxy,
            Type type, UnityEditPlan plan = null)
        {
            bool batch = args["variables"] != null;
            Require(!batch || (args["variable"] == null && args["declaredType"] == null &&
                args["value"] == null && args["index"] == null), "Choose either one variable or variables.");
            var rows = batch ? args["variables"] as JArray : new JArray(args);
            Require(rows != null && rows.Count > 0, "Missing variables.");
            var before = new JObject();
            var requested = new JObject();
            var fields = Fields(type).ToDictionary(f => f.Name);
            var changes = new Dictionary<string, Func<object>>();
            var indices = new HashSet<(string, int)>();
            using var serialized = proxy ? new SerializedObject(proxy) : null;
            foreach (JObject row in rows)
            {
                if (batch) UnityEditPlan.Fields(row, "variable", "declaredType", "value", "index");
                string name = UnityEditPlan.Text(row, "variable");
                Require(fields.TryGetValue(name, out var field), "Variable not found: " + name);
                Require(field.FieldType.FullName == (string)row["declaredType"], "Declared variable type mismatch.");
                if (proxy)
                {
                    Require(serialized.FindProperty(name)?.editable == true, "Not a serialized field: " + name);
                    before[name] = Value(field.GetValue(proxy));
                }
                if (row["index"] != null)
                {
                    var old = proxy ? field.GetValue(proxy) as Array : null;
                    Require(row["index"].Type == JTokenType.Integer, "Expected integer index.");
                    int index = (int)row["index"];
                    Require(old != null && index >= 0 && index < old.Length && !indices.Contains((name, -1))
                        && indices.Add((name, index)), "Invalid or repeated array index.");
                    var get = Input(row["value"], field.FieldType.GetElementType(), plan);
                    var previous = changes.TryGetValue(name, out var existing) ? existing : () => old.Clone();
                    changes[name] = () => { var array = (Array)previous(); array.SetValue(get(), index); return array; };
                }
                else
                {
                    Require(!changes.ContainsKey(name), "Repeated variable: " + name);
                    indices.Add((name, -1));
                    changes[name] = Input(row["value"], field.FieldType, plan);
                }
                if (plan == null) requested[name] = Value(changes[name]());
            }
            result["before"] = UnityEditPlan.WireValue(batch ? before : before.First.First);
            result["requested"] = batch ? requested : requested.First.First;
            if (plan != null)
                plan.Verify(() =>
                {
                    foreach (var pair in changes)
                        Require(JToken.DeepEquals(Value(pair.Value()), Value(fields[pair.Key].GetValue(proxy))),
                            "Variable readback failed: " + pair.Key);
                });
            return target =>
            {
                proxy = target;
                using var so = new SerializedObject(target);
                foreach (var pair in changes)
                {
                    var value = pair.Value();
                    WriteValue(so.FindProperty(pair.Key), value);
                    requested[pair.Key] = Value(value);
                }
                so.ApplyModifiedProperties();
                PrefabUtility.RecordPrefabInstancePropertyModifications(target);
                result["verifiedVariables"] = requested;
                if (plan == null) VerifyVariables(target, result);
                result["after"] = batch ? requested : requested.First.First;
            };
        }

        static void VerifyVariables(UdonSharpBehaviour target, JObject result)
        {
            var expected = (JObject)result["verifiedVariables"];
            foreach (var field in Fields(target.GetType()).Where(f => expected[f.Name] != null))
                Require(JToken.DeepEquals(expected[field.Name], Value(field.GetValue(target))), "Variable readback failed: " + field.Name);
        }
    }
}
