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
        static Vector3 Vector(JToken token) => (Vector3)ComponentCrudCore.ConvertValue(token, typeof(Vector3));

        readonly Dictionary<string, int> rendererSlots = new();
        readonly Dictionary<string, string> parents = new();

        string Node(JToken token, GameObject obj)
        {
            if (!obj) return (string)token["$ref"];
            var key = Id(obj);
            var parent = obj.transform.parent;
            if (!parents.ContainsKey(key) && parent) parents[key] = Node(null, parent.gameObject);
            return key;
        }

        void SetParent(string child, JToken token, GameObject parent)
        {
            var key = Node(token, parent);
            parents[child] = key;
            while (key != null)
            {
                Need(key != child, "Invalid parenting cycle.");
                parents.TryGetValue(key, out key);
            }
        }

        static JObject Values(JObject args) => args["values"] == null ? new JObject() :
            args["values"] as JObject ?? throw new InvalidOperationException("Expected values object.");

        void PlanCreate(JObject a, bool prefab)
        {
            Fields(a, "name", "parent", "position", "scale", prefab ? "assetPath" : "primitive");
            string name = Text(a, "name");
            Need(!name.Contains("/"), "Invalid hierarchy segment.");
            var parent = a["parent"] == null ? null : Target<GameObject>(a["parent"]);
            GameObject source = null;
            PrimitiveType primitive = default;
            if (prefab)
            {
                var path = GeneratedAssetPaths.ValidateNewAssetPath(Text(a, "assetPath"));
                source = AssetDatabase.LoadAssetAtPath<GameObject>(path);
                Need(source && PrefabUtility.IsPartOfPrefabAsset(source), "Missing prefab.");
                Before("prefab", Id(source));
            }
            else if (a["primitive"] != null)
                Need(Enum.TryParse(Text(a, "primitive"), out primitive) && Enum.IsDefined(typeof(PrimitiveType), primitive), "Invalid primitive.");
            var position = a["position"] == null ? (Vector3?)null : Vector(a["position"]);
            var scale = a["scale"] == null ? (Vector3?)null : Vector(a["scale"]);
            var key = step + ".object";
            if (parent != null) SetParent(key, a["parent"], parent());
            var renderers = source ? source.GetComponents<Renderer>() : null;
            rendererSlots[key] = prefab ? (renderers.Length == 1 ? renderers[0].sharedMaterials.Length : 0)
                : a["primitive"] != null ? 1 : 0;
            GameObject go = null;
            Apply(() =>
            {
                go = prefab ? (GameObject)PrefabUtility.InstantiatePrefab(source, Scene) :
                    a["primitive"] != null ? GameObject.CreatePrimitive(primitive) : new GameObject();
                Undo.RegisterCreatedObjectUndo(go, Label);
                Undo.RegisterFullObjectHierarchyUndo(go, Label);
                go.name = name;
                if (parent != null) Undo.SetTransformParent(go.transform, parent().transform, Label);
                if (position.HasValue) go.transform.localPosition = position.Value;
                if (scale.HasValue) go.transform.localScale = scale.Value;
                PrefabUtility.RecordPrefabInstancePropertyModifications(go.transform);
            });
            Output("object", typeof(GameObject), () => go);
            Output("transform", typeof(Transform), () => go ? go.transform : null);
            Verify(() => Need(go && go.name == name && go.scene == Scene, "Creation failed: " + name));
        }

        void PlanObject(JObject a, string op)
        {
            Fields(a, "target", op);
            var get = Target<GameObject>(a["target"]);
            var current = get();
            var key = Node(a["target"], current);
            Unique(key + "/" + op);
            if (op == "active")
            {
                Need(a["active"]?.Type == JTokenType.Boolean, "Expected active.");
                bool active = (bool)a["active"];
                if (current) Before(op, current.activeSelf);
                Apply(() =>
                {
                    var go = get();
                    Undo.RecordObject(go, Label);
                    go.SetActive(active);
                    PrefabUtility.RecordPrefabInstancePropertyModifications(go);
                });
                Verify(() => Need(get().activeSelf == active, "Active state mismatch."));
            }
            else
            {
                var parent = Target<GameObject>(a["parent"]);
                SetParent(key, a["parent"], parent());
                if (current)
                {
                    Before(op, current.transform.parent ? Id(current.transform.parent.gameObject) : null);
                }
                Apply(() => Undo.SetTransformParent(get().transform, parent().transform, Label));
                Verify(() => Need(get().transform.parent == parent().transform, "Parent mismatch."));
            }
        }

        void PlanComponent(JObject a)
        {
            Fields(a, "target", "type", "values");
            var get = Target<GameObject>(a["target"]);
            var type = ComponentCrudCore.ResolveComponentType(Text(a, "type"));
            Need(type == typeof(Light) || type == typeof(BoxCollider) || type == typeof(SphereCollider) ||
                type == typeof(AudioSource), "Only supported native components can be created.");
            var values = Values(a);
            var setters = new List<Action<Component>>();
            var verify = new List<Func<Component, bool>>();
            foreach (var field in values.Properties())
            {
                // Use native writable data properties only on the fixed creation types.
                var property = type.GetProperty(field.Name);
                Need(property != null && property.DeclaringType == type && property.GetSetMethod()?.IsStatic == false &&
                     property.GetGetMethod() != null && property.GetIndexParameters().Length == 0 &&
                     (property.PropertyType == typeof(float) || property.PropertyType == typeof(bool) ||
                      property.PropertyType == typeof(Vector3) || property.PropertyType == typeof(Color) || property.PropertyType.IsEnum),
                     "Unsupported creation field: " + field.Name);
                var value = ComponentCrudCore.ConvertValue(field.Value, property.PropertyType);
                setters.Add(c => property.SetValue(c, value));
                verify.Add(c =>
                {
                    var actual = property.GetValue(c);
                    var equal = Equals(actual, value);
                    if (actual is float || actual is bool)
                        FieldReadback(c.gameObject, "component", type.FullName, property.Name, actual, equal);
                    return equal;
                });
            }
            Component component = null;
            Apply(() =>
            {
                component = Undo.AddComponent(get(), type);
                Need(component, "Could not add component.");
                Undo.RegisterCompleteObjectUndo(component, Label);
                foreach (var set in setters) set(component);
                PrefabUtility.RecordPrefabInstancePropertyModifications(component);
            });
            Output("component", type, () => component);
            Verify(() => Need(component && verify.All(check => check(component)), "Component readback mismatch."));
        }

        void PlanBlend(JObject a)
        {
            Fields(a, "target", "name", "weight");
            var renderer = Target<SkinnedMeshRenderer>(a["target"])();
            Need(renderer && renderer.sharedMesh, "Existing skinned renderer required.");
            var name = Text(a, "name");
            var index = renderer.sharedMesh.GetBlendShapeIndex(name);
            Need(index >= 0 && a["weight"] != null, "Unknown blend shape or missing weight.");
            var weight = (float)a["weight"];
            Before("weight", renderer.GetBlendShapeWeight(index));
            Apply(() =>
            {
                Undo.RecordObject(renderer, Label);
                renderer.SetBlendShapeWeight(index, weight);
                PrefabUtility.RecordPrefabInstancePropertyModifications(renderer);
            });
            Verify(() =>
            {
                var actual = renderer.GetBlendShapeWeight(index);
                var equal = Mathf.Approximately(actual, weight);
                FieldReadback(renderer, "blend", renderer.GetType().FullName, name, actual, equal);
                Need(equal, "Blend shape mismatch.");
            });
        }

        void PlanPrefab(JObject a)
        {
            Fields(a, "target", "path");
            var get = Target<GameObject>(a["target"]);
            var path = Text(a, "path");
            Need(path.EndsWith(".prefab", StringComparison.OrdinalIgnoreCase), "Expected .prefab.");
            Track(path, true);
            prefabs.Add((step, path, () =>
            {
                PrefabUtility.SaveAsPrefabAsset(get(), path, out bool ok);
                Need(ok, "Could not save prefab.");
            }));
        }
    }
}
