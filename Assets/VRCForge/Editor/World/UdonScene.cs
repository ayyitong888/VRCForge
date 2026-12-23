using System;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using Newtonsoft.Json.Linq;
using UdonSharp;
using UdonSharpEditor;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using VRC.Udon;
using Object = UnityEngine.Object;
using static VRCForge.Editor.UdonSource;

namespace VRCForge.Editor
{
    internal static class UdonScene
    {
        internal static string Id(Object obj) => obj ? GlobalObjectId.GetGlobalObjectIdSlow(obj).ToString() : null;

        internal static Object Resolve(string id)
        {
            Require(GlobalObjectId.TryParse(id, out var key), "Expected a GlobalObjectId.");
            var obj = GlobalObjectId.GlobalObjectIdentifierToObjectSlow(key);
            Require(obj && Id(obj) == id, "Object identity missing or changed.");
            return obj;
        }

        internal static UdonSharpBehaviour Proxy(string id)
        {
            var obj = Resolve(id);
            var proxy = obj is UdonBehaviour backing ? UdonSharpEditorUtility.GetProxyBehaviour(backing) : obj as UdonSharpBehaviour;
            Require(proxy, "No corresponding UdonSharp proxy.");
            return proxy;
        }

        private static JToken Value(object value)
        {
            if (value is Object obj)
                return obj ? new JObject { ["globalObjectId"] = Id(obj), ["type"] = obj.GetType().FullName,
                    ["name"] = obj.name, ["backingId"] = obj is UdonSharpBehaviour proxy
                        ? Id(UdonSharpEditorUtility.GetBackingUdonBehaviour(proxy)) : null } : JValue.CreateNull();
            if (value is Array array) return new JArray(array.Cast<object>().Select(Value));
            return value == null ? JValue.CreateNull() : JToken.FromObject(ComponentCrudCore.DescribeValue(value));
        }

        private static IEnumerable<FieldInfo> Fields(Type type)
        {
            const BindingFlags flags = BindingFlags.Public | BindingFlags.NonPublic
                | BindingFlags.Instance | BindingFlags.DeclaredOnly;
            for (; type != typeof(UdonSharpBehaviour); type = type.BaseType)
                foreach (var field in type.GetFields(flags))
                    if (!field.IsNotSerialized && !field.IsInitOnly
                        && (field.IsPublic || field.IsDefined(typeof(SerializeField), false)))
                        yield return field;
        }

        internal static JObject Describe(UdonSharpBehaviour proxy)
        {
            var backing = UdonSharpEditorUtility.GetBackingUdonBehaviour(proxy);
            var fields = Fields(proxy.GetType());
            return new JObject { ["objectId"] = Id(proxy.gameObject), ["behaviourId"] = Id(proxy),
                ["backingId"] = Id(backing), ["scenePath"] = proxy.gameObject.scene.path,
                ["programGuid"] = backing && backing.programSource ? AssetDatabase.AssetPathToGUID(AssetDatabase.GetAssetPath(backing.programSource)) : null,
                ["syncMode"] = backing ? backing.SyncMethod.ToString() : null,
                ["variables"] = new JArray(fields.Select(f => new JObject { ["variable"] = f.Name,
                    ["declaredType"] = f.FieldType.FullName, ["value"] = Value(f.GetValue(proxy)) })) };
        }

        private static object ConvertInput(JToken token, Type type)
        {
            Require(token != null, "Missing value.");
            if (type.IsArray && token is JArray items)
            {
                var array = Array.CreateInstance(type.GetElementType(), items.Count);
                for (int i = 0; i < items.Count; i++) array.SetValue(ConvertInput(items[i], type.GetElementType()), i);
                return array;
            }
            if (typeof(Object).IsAssignableFrom(type) && token.Type != JTokenType.Null)
            {
                var obj = Resolve((string)token["globalObjectId"]);
                if (obj is UdonBehaviour backing && typeof(UdonSharpBehaviour).IsAssignableFrom(type))
                    obj = UdonSharpEditorUtility.GetProxyBehaviour(backing);
                if (obj is UdonSharpBehaviour proxy && type == typeof(UdonBehaviour))
                    obj = UdonSharpEditorUtility.GetBackingUdonBehaviour(proxy);
                Require(obj && type.IsInstanceOfType(obj), "Incompatible object reference.");
                return obj;
            }
            Require(!type.IsValueType || token.Type != JTokenType.Null, "Null for a value type.");
            return ComponentCrudCore.ConvertValue(token, type);
        }

        internal static void Apply(JObject args, JObject result, GameObject go, UdonSharpBehaviour proxy,
            UdonSharpProgramAsset program, bool variable, bool preview)
        {
            var scene = go.scene;
            Require(scene.isLoaded && scene.path.EndsWith(".unity", StringComparison.Ordinal)
                && !EditorUtility.IsPersistent(go),
                "A loaded scene target with a .unity path is required.");
            Require(UdonDiagnostics.Current(program), "Program has no confirmed current compilation.");
            var type = program.sourceCsScript.GetClass();
            Require(type != null && typeof(UdonSharpBehaviour).IsAssignableFrom(type), "Missing proxy class.");
            var matches = go.GetComponents(type).Cast<UdonSharpBehaviour>().ToArray();
            if (!variable)
            {
                if ((string)args["operation"] == "create")
                {
                    Require(!proxy && matches.Length <= 1, "Ambiguous create target.");
                    proxy = matches.SingleOrDefault();
                    if (proxy) Require(UdonSharpEditorUtility.GetBackingUdonBehaviour(proxy)?.programSource == program,
                        "Existing proxy needs explicit rebind.");
                }
                else Require((string)args["operation"] == "rebind" && proxy && proxy.gameObject == go
                    && proxy.GetType() == type, "Rebind requires the exact same-class proxy on this object.");
            }
            var backing = proxy ? UdonSharpEditorUtility.GetBackingUdonBehaviour(proxy) : null;
            FieldInfo field = null;
            object next = null;
            if (variable)
            {
                Require(proxy && proxy.GetType() == type && backing && backing.programSource == program, "Program mismatch.");
                var name = (string)args["variable"];
                field = Fields(type).FirstOrDefault(f => f.Name == name);
                Require(field != null, $"Variable not found: {name}.");
                Require(field.FieldType.FullName == (string)args["declaredType"], "Declared variable type mismatch.");
                var old = field.GetValue(proxy);
                result["before"] = Value(old);
                if (args["index"] != null)
                {
                    var array = (Array)((Array)old).Clone();
                    array.SetValue(ConvertInput(args["value"], field.FieldType.GetElementType()), (int)args["index"]);
                    next = array;
                }
                else next = ConvertInput(args["value"], field.FieldType);
                result["requested"] = Value(next);
            }
            result["sceneSaved"] = false;
            result["objectId"] = Id(go);
            if (proxy) result["binding"] = Describe(proxy);
            if (preview || (!variable && backing && backing.programSource == program)) return;

            result["mutationStarted"] = true;
            Undo.IncrementCurrentGroup();
            int group = Undo.GetCurrentGroup();
            const string label = "VRCForge: Edit UdonSharp behaviour";
            Undo.SetCurrentGroupName(label);
            try
            {
                if (!proxy)
                {
                    var warnings = new JArray();
                    void CaptureWarning(string message, string stack, LogType kind)
                    {
                        if (kind == LogType.Warning) warnings.Add(message);
                    }
                    Application.logMessageReceived += CaptureWarning;
                    try { proxy = UdonSharpUndo.AddComponent(go, type); }
                    finally { Application.logMessageReceived -= CaptureWarning; }
                    backing = proxy ? UdonSharpEditorUtility.GetBackingUdonBehaviour(proxy) : null;
                    if (!backing && warnings.Count > 0)
                    {
                        result["warnings"] = warnings;
                        throw new InvalidOperationException((string)warnings[0]);
                    }
                }
                Require(backing, "No backing behaviour.");
                Undo.RegisterCompleteObjectUndo(new Object[] { proxy, backing }, label);
                if (!variable)
                {
                    backing.programSource = program;
                    if (program.behaviourSyncMode != BehaviourSyncMode.Any && program.behaviourSyncMode != BehaviourSyncMode.NoVariableSync)
                        backing.SyncMethod = (VRC.SDKBase.Networking.SyncType)Enum.Parse(
                            typeof(VRC.SDKBase.Networking.SyncType), program.behaviourSyncMode.ToString());
                    var serialized = new SerializedObject(backing);
                    serialized.FindProperty("serializedProgramAsset").objectReferenceValue = program.GetSerializedUdonProgramAsset();
                    serialized.ApplyModifiedProperties();
                }
                else field.SetValue(proxy, next);
                UdonSharpEditorUtility.CopyProxyToUdon(proxy);
                Require(backing.programSource == program, "Program readback failed.");
                if (variable)
                {
                    UdonSharpEditorUtility.CopyUdonToProxy(proxy);
                    result["after"] = Value(field.GetValue(proxy));
                    Require(JToken.DeepEquals(result["after"], result["requested"]), "Variable readback failed.");
                }
                PrefabUtility.RecordPrefabInstancePropertyModifications(proxy);
                PrefabUtility.RecordPrefabInstancePropertyModifications(backing);
                EditorSceneManager.MarkSceneDirty(scene);
                result["binding"] = Describe(proxy);
                Undo.FlushUndoRecordObjects();
                Undo.CollapseUndoOperations(group);
                result["changed"] = true;
            }
            catch
            {
                Undo.FlushUndoRecordObjects();
                Undo.RevertAllDownToGroup(group);
                result["executed"] = true;
                result["mutationStarted"] = false;
                result["rolledBack"] = true;
                throw;
            }
        }
    }
}
