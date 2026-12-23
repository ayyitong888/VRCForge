using System;
using System.Collections.Generic;
using System.IO;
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
            Require(scene.isLoaded && !scene.isDirty && scene.path.EndsWith(".unity", StringComparison.Ordinal)
                && !EditorUtility.IsPersistent(go) && !PrefabUtility.IsPartOfPrefabInstance(go),
                "A saved, clean, non-prefab scene target is required.");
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
            result["objectId"] = Id(go);
            if (proxy) result["binding"] = Describe(proxy);
            if (preview || (!variable && backing && backing.programSource == program)) return;

            result["mutationStarted"] = true;
            Undo.IncrementCurrentGroup();
            int group = Undo.GetCurrentGroup();
            var original = File.ReadAllBytes(scene.path);
            bool saving = false;
            try
            {
                Undo.RegisterFullObjectHierarchyUndo(go, "UdonSharp binding");
                bool created = !proxy;
                if (created)
                {
                    proxy = UdonSharpComponentExtensions.AddUdonSharpComponent(go, type);
                    Undo.RegisterCreatedObjectUndo(proxy, "Create UdonSharp proxy");
                    backing = UdonSharpEditorUtility.GetBackingUdonBehaviour(proxy);
                    Require(backing, "SDK created no backing behaviour.");
                    Undo.RegisterCreatedObjectUndo(backing, "Create Udon backing");
                }
                Require(backing, "No backing behaviour.");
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
                EditorUtility.SetDirty(proxy);
                EditorUtility.SetDirty(backing);
                EditorSceneManager.MarkSceneDirty(scene);
                saving = true;
                // SDK RunBehaviourSetup queues its HideInInspector and SetDirty calls.
                // Save on that same delay queue, after the SDK, exactly once.
                if (created)
                {
                    string id = (string)args["operationId"];
                    string path = (string)args["scriptPath"];
                    UdonDiagnostics.Begin(path, id, false, null);
                    result["settling"] = true;
                    EditorApplication.delayCall += () =>
                    {
                        try
                        {
                            Require(proxy && backing && backing.programSource == program && scene.isLoaded
                                && EditorSceneManager.SaveScene(scene), "SDK binding save failed.");
                            Undo.CollapseUndoOperations(group);
                            UdonDiagnostics.Settled(id, "done");
                        }
                        catch (Exception ex)
                        {
                            Undo.RevertAllDownToGroup(group);
                            UdonDiagnostics.Settled(id, ex.Message);
                        }
                    };
                    result["changed"] = true;
                    return;
                }
                Require(EditorSceneManager.SaveScene(scene), "Scene save failed.");
                result["binding"] = Describe(proxy);
                result["changed"] = true;
                Undo.CollapseUndoOperations(group);
            }
            catch
            {
                Undo.RevertAllDownToGroup(group);
                if (saving && !File.ReadAllBytes(scene.path).SequenceEqual(original))
                {
                    var temp = scene.path + Guid.NewGuid().ToString("N") + "~";
                    File.WriteAllBytes(temp, original);
                    File.Replace(temp, scene.path, null);
                }
                throw;
            }
        }
    }
}
