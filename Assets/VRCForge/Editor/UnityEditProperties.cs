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
    internal sealed partial class UnityEditPlan
    {
        static bool Protected(Component component, SerializedProperty field)
        {
            var root = field.propertyPath.Split('.')[0];
            if (!field.editable || SceneMutationJournal.SkippedRootSerializedProperties.Contains(root) ||
                root == "m_EditorClassIdentifier" || root == "m_Father" || root == "m_Children" ||
                root == "m_RootOrder" || field.propertyType == SerializedPropertyType.ManagedReference ||
                field.propertyType == SerializedPropertyType.ArraySize) return true;
            if (component is Behaviour && root == "m_Enabled") return false;
            if (WorldOwned?.Invoke(component, root) == true) return true;
            if (component is MonoBehaviour)
            {
                var info = ComponentCrudCore.ResolveSerializedRootField(component.GetType(), root);
                if (info.IsInitOnly || info.IsNotSerialized || info.IsStatic ||
                    (!info.IsPublic && !info.IsDefined(typeof(SerializeField), true))) return true;
                // UnityEvent persistent calls store method names and argument types.
                if (typeof(UnityEngine.Events.UnityEventBase).IsAssignableFrom(info.FieldType)) return true;
            }
            return false;
        }

        static JToken Describe(object value)
        {
            if (value is Object obj) return obj ? new JObject { ["globalObjectId"] = Id(obj), ["type"] = obj.GetType().FullName }
                : JValue.CreateNull();
            return value == null ? JValue.CreateNull() : JToken.FromObject(ComponentCrudCore.DescribeValue(value));
        }

        static IEnumerable<SerializedProperty> Leaves(SerializedObject so)
        {
            using var it = so.GetIterator();
            bool enter = true;
            while (it.NextVisible(enter))
            {
                enter = it.propertyType == SerializedPropertyType.Generic && it.name != "m_PersistentCalls";
                if (!enter && it.propertyType != SerializedPropertyType.ArraySize) yield return it;
            }
        }

        internal static object Read(JObject query)
        {
            try
            {
                Fields(query, "paths", "types", "fields", "offset", "limit");
                var paths = query["paths"]?.Values<string>().ToArray() ?? Array.Empty<string>();
                var types = query["types"]?.Values<string>().Select(ComponentCrudCore.ResolveComponentType).ToArray() ?? Array.Empty<Type>();
                var fields = query["fields"]?.Values<string>().ToArray() ?? Array.Empty<string>();
                var offset = (int?)query["offset"] ?? 0;
                var limit = (int?)query["limit"] ?? 128;
                Need(offset >= 0 && limit > 0 && limit <= 1024, "Invalid property page.");
                var rows = new JArray();
                int total = 0, missing = 0;
                var scene = SceneManager.GetActiveScene();
                foreach (var go in scene.GetRootGameObjects())
                foreach (var tr in go.GetComponentsInChildren<Transform>(true))
                {
                    var path = ComponentCrudCore.GetHierarchyPath(tr);
                    if (paths.Length > 0 && !paths.Any(p => path == p || path.StartsWith(p + "/", StringComparison.Ordinal))) continue;
                    if (paths.Contains(path)) EngramJournal.ObserveRoots(new[] { tr.gameObject });
                    foreach (var component in tr.GetComponents<Component>())
                    {
                        if (!component) { missing++; continue; }
                        if (types.Length > 0 && !types.Any(t => t.IsInstanceOfType(component))) continue;
                        using var so = new SerializedObject(component);
                        foreach (var it in Leaves(so))
                        {
                            string name = it.propertyPath;
                            if (fields.Length > 0 && !fields.Any(f => name == f || name.StartsWith(f + ".", StringComparison.Ordinal))) continue;
                            if (total++ < offset || rows.Count >= limit) continue;
                            var entry = new JObject { ["path"] = path, ["componentType"] = component.GetType().FullName,
                                ["componentId"] = Id(component), ["field"] = name, ["type"] = it.type };
                            try
                            {
                                entry["value"] = Describe(ComponentCrudCore.ReadSerializedPropertyValue(it));
                                entry["writable"] = !Protected(component, it);
                                if (it.propertyType == SerializedPropertyType.ObjectReference && !it.objectReferenceValue)
                                    entry["referenceState"] = it.objectReferenceInstanceIDValue == 0 ? "unassigned" : "missing";
                            }
                            catch (Exception ex) { entry["unsupported"] = ex.Message; }
                            rows.Add(entry);
                        }
                    }
                }
                var next = offset + rows.Count;
                return VRCForgeToolResult.Completed("Serialized component fields.", new { ok = true, scenePath = scene.path,
                    total, offset, returned = rows.Count, truncated = next < total, missingComponents = missing,
                    nextOffset = next < total ? (int?)next : null, rows });
            }
            catch (Exception ex) { return VRCForgeToolResult.Failed(ex.Message); }
        }

        Dictionary<string, Func<object>> SerializedUpdates(
            Component component,
            JObject values,
            bool captureBefore,
            Dictionary<string, Func<Object>> plannedReferences = null)
        {
            var updates = new Dictionary<string, Func<object>>();
            using var so = new SerializedObject(component);
            var visible = new HashSet<string>(Leaves(so).Select(p => p.propertyPath));
            foreach (var field in values.Properties())
            {
                var property = ComponentCrudCore.ResolveSerializedProperty(so, field.Name);
                Need(visible.Contains(property.propertyPath) && !Protected(component, property), "Protected serialized field: " + field.Name);
                if (captureBefore)
                {
                    var key = Id(component) + "/" + property.propertyPath;
                    Unique(key);
                    Before(key, Describe(ComponentCrudCore.ReadSerializedPropertyValue(property)));
                }
                if (property.propertyType == SerializedPropertyType.ObjectReference && field.Value.Type != JTokenType.Null)
                {
                    var type = ComponentCrudCore.ResolveSerializedObjectReferenceType(property);
                    Func<Object> get;
                    if (plannedReferences != null && plannedReferences.TryGetValue(field.Name, out var planned))
                    {
                        var resolved = planned();
                        Need(resolved && type.IsInstanceOfType(resolved),
                            "Serialized object reference type mismatch: " + field.Name);
                        get = planned;
                    }
                    else get = Resolve(field.Value, type, out _);
                    updates.Add(property.propertyPath, () => get());
                }
                else
                {
                    var value = ComponentCrudCore.ConvertSerializedPropertyValue(field.Value, property);
                    updates.Add(property.propertyPath, () => value);
                }
            }
            return updates;
        }

        void WriteSerializedUpdates(Component component, Dictionary<string, Func<object>> updates)
        {
            using var serialized = new SerializedObject(component);
            foreach (var update in updates)
                ComponentCrudCore.WriteSerializedPropertyValue(serialized.FindProperty(update.Key), update.Value());
            serialized.ApplyModifiedProperties();
        }

        void VerifySerializedUpdates(Component component, Dictionary<string, Func<object>> updates, Object observationOwner, string operation)
        {
            using var serialized = new SerializedObject(component);
            foreach (var update in updates)
            {
                var actual = ComponentCrudCore.ReadSerializedPropertyValue(serialized.FindProperty(update.Key));
                var equal = Equals(actual, update.Value());
                FieldReadback(observationOwner, operation, component.GetType().FullName, update.Key, Describe(actual), equal);
                Need(equal, "Field readback mismatch: " + update.Key);
            }
        }

        void PlanProperties(JObject a)
        {
            Fields(a, "edits");
            Need(a["edits"] is JArray editsArray && editsArray.Count > 0, "Expected edits.");
            foreach (JObject edit in (JArray)a["edits"])
            {
                Fields(edit, "target", "values");
                var component = Target<Component>(edit["target"])();
                Need(component, "Use an existing component identity for serialized edits.");
                var values = edit["values"] as JObject;
                Need(values != null && values.Count > 0, "Expected serialized fields.");
                var updates = SerializedUpdates(component, values, true);
                Apply(() =>
                {
                    WriteSerializedUpdates(component, updates);
                    PrefabUtility.RecordPrefabInstancePropertyModifications(component);
                });
                Verify(() => VerifySerializedUpdates(component, updates, component, "properties"));
            }
        }
    }
}
