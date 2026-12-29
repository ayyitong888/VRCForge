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
        internal static Action<UnityEditPlan, JObject> Wardrobe;
        internal void EditAsset(Object asset)
        {
            var path = AssetDatabase.GetAssetPath(asset);
            if (saveAssets.ContainsKey(path)) return;
            Need(!AssetDatabase.LoadAllAssetsAtPath(path).Any(x => x && EditorUtility.IsDirty(x)),
                "Unsaved asset changes: " + path);
            Track(path, false);
            Save(path, asset, false);
        }

        void PlanMaterial(JObject a, bool createNew)
        {
            if (createNew) Fields(a, "path", "shader", "values");
            else Fields(a, "path", "values");
            var path = Text(a, "path");
            Need(path.EndsWith(".mat", StringComparison.OrdinalIgnoreCase), "Expected .mat.");
            Track(path, createNew);
            Material material = createNew ? null : AssetDatabase.LoadAssetAtPath<Material>(path);
            Need(createNew || (material && !EditorUtility.IsDirty(material)), "Expected saved material.");
            var shader = createNew ? Shader.Find(Text(a, "shader")) : material.shader;
            Need(shader, "Shader unavailable.");
            Before("shader", shader.name);
            var values = Values(a);
            Need(createNew || values.Count > 0, "Empty material edit.");
            Fields(values, "Color", "Vector", "Texture", "Keyword", "Float", "Range", "Int", "RenderQueue", "GlobalIlluminationFlags");
            var setters = new List<Action>();
            var checks = new List<Action>();
            var stage = "before save";
            void Check<T>(string field, T expected, Func<T> read, Func<T, T, bool> matches)
            {
                checks.Add(() =>
                {
                    var actual = read();
                    if (matches(actual, expected)) return;
                    string Format(object value) => Describe(value).ToString(Newtonsoft.Json.Formatting.None);
                    string context = "";
                    if (field.StartsWith("Keyword.", StringComparison.Ordinal))
                    {
                        var flags = material.globalIlluminationFlags;
                        context = $", GlobalIlluminationFlags={(int)flags} ({flags})";
                    }
                    throw new InvalidOperationException($"Material mismatch {stage}: {path} {field} " +
                        $"expected {Format(expected)}, actual {Format(actual)}{context}");
                });
            }
            foreach (var group in values.Properties())
            {
                if (group.Name == "GlobalIlluminationFlags")
                {
                    Need(group.Value.Type == JTokenType.Integer, "Expected integer GlobalIlluminationFlags.");
                    var flags = (MaterialGlobalIlluminationFlags)(int)group.Value;
                    const MaterialGlobalIlluminationFlags mask = MaterialGlobalIlluminationFlags.AnyEmissive |
                        MaterialGlobalIlluminationFlags.EmissiveIsBlack;
                    Need((flags & ~mask) == 0, "Invalid GlobalIlluminationFlags: " + group.Value);
                    if (material) Before(group.Name, (int)material.globalIlluminationFlags);
                    setters.Add(() => material.globalIlluminationFlags = flags);
                    Check(group.Name, (int)flags, () => (int)material.globalIlluminationFlags, (x, y) => x == y);
                    continue;
                }
                if (group.Name == "RenderQueue")
                {
                    Need(group.Value.Type == JTokenType.Integer, "Expected integer render queue.");
                    int queue = (int)group.Value;
                    Need(queue >= -1 && queue <= 5000, "Invalid render queue.");
                    if (material) Before("RenderQueue", Generic.UnityMaterialPropertyInspect.ReadRawRenderQueue(material));
                    setters.Add(() => material.renderQueue = queue);
                    Check(group.Name, queue, () => Generic.UnityMaterialPropertyInspect.ReadRawRenderQueue(material), (x, y) => x == y);
                    continue;
                }
                foreach (var entry in ((JObject)group.Value).Properties())
                {
                    string name = entry.Name;
                    if (group.Name == "Keyword")
                    {
                        var keyword = shader.keywordSpace.FindKeyword(name);
                        Need(keyword.isValid && entry.Value.Type == JTokenType.Boolean, "Invalid shader keyword: " + name);
                        bool on = (bool)entry.Value;
                        if (material) Before(name, material.IsKeywordEnabled(keyword));
                        setters.Add(() => material.SetKeyword(keyword, on));
                        Check("Keyword." + name, on, () => material.IsKeywordEnabled(keyword), (x, y) => x == y);
                        continue;
                    }
                    int index = shader.FindPropertyIndex(name);
                    Need(index >= 0 && shader.GetPropertyType(index).ToString() == group.Name, "Shader property mismatch: " + name);
                    if (group.Name == "Texture")
                    {
                        var texture = entry.Value.Type == JTokenType.Null ? null :
                            AssetDatabase.LoadAssetAtPath<Texture>(GeneratedAssetPaths.ValidateNewAssetPath((string)entry.Value));
                        Need(entry.Value.Type == JTokenType.Null || texture, "Missing texture.");
                        if (material) Before(name, Describe(material.GetTexture(name)));
                        if (texture) identities[Id(texture)] = AssetDatabase.GetAssetPath(texture);
                        setters.Add(() => material.SetTexture(name, texture));
                        Check("Texture." + name, texture, () => material.GetTexture(name), (x, y) => x == y);
                    }
                    else if (group.Name == "Vector")
                    {
                        var vector = (Vector4)ComponentCrudCore.ConvertValue(entry.Value, typeof(Vector4));
                        if (material) Before(name, Describe(material.GetVector(name)));
                        setters.Add(() => material.SetVector(name, vector));
                        Check("Vector." + name, vector, () => material.GetVector(name), (x, y) => x == y);
                    }
                    else if (group.Name == "Float" || group.Name == "Range" || group.Name == "Int")
                    {
                        Need(entry.Value.Type == JTokenType.Integer || entry.Value.Type == JTokenType.Float,
                            "Expected numeric shader property value: " + name);
                        var number = entry.Value.Value<double>();
                        if (group.Name == "Int")
                        {
                            Need(number == Math.Truncate(number) && number >= int.MinValue && number <= int.MaxValue,
                                "Shader integer value must be an Int32: " + name);
                            int value = (int)number;
                            if (material) Before(name, material.GetInteger(name));
                            setters.Add(() => material.SetInteger(name, value));
                            Check("Int." + name, value, () => material.GetInteger(name), (x, y) => x == y);
                        }
                        else
                        {
                            var value = (float)number;
                            Need(!float.IsNaN(value) && !float.IsInfinity(value), "Shader scalar value exceeds float32: " + name);
                            if (material) Before(name, material.GetFloat(name));
                            setters.Add(() => material.SetFloat(name, value));
                            Check(group.Name + "." + name, value, () => material.GetFloat(name), (x, y) => x == y);
                        }
                    }
                    else
                    {
                        var color = (Color)ComponentCrudCore.ConvertValue(entry.Value, typeof(Color));
                        if (material) Before(name, Describe(material.GetColor(name)));
                        setters.Add(() => material.SetColor(name, color));
                        Check("Color." + name, color, () => material.GetColor(name), (x, y) => x == y);
                    }
                }
            }
            Apply(() =>
            {
                if (createNew) material = new Material(shader) { name = Path.GetFileNameWithoutExtension(path) };
                else Undo.RegisterCompleteObjectUndo(material, Label);
                Save(path, material, createNew);
                foreach (var set in setters) set();
            });
            Verify(() =>
            {
                Need(material, $"Material missing {stage}: {path}");
                foreach (var check in checks) check();
                stage = "after save";
            });
            Output("material", typeof(Material), () => material);
        }

        void PlanSlot(JObject a)
        {
            Fields(a, "target", "material", "index");
            var get = Resolve(a["target"], typeof(Object), out var type);
            Need(type == typeof(GameObject) || typeof(Renderer).IsAssignableFrom(type), "Expected renderer or object.");
            Renderer ResolveRenderer()
            {
                var obj = get();
                return obj is GameObject go ? go.GetComponents<Renderer>().Single() : obj as Renderer;
            }
            var material = Target<Material>(a["material"]);
            Need(a["index"] == null || a["index"].Type == JTokenType.Integer, "Expected integer slot.");
            int index = (int?)a["index"] ?? 0;
            Need(index >= 0, "Invalid slot.");
            if (get())
            {
                var renderer = ResolveRenderer();
                Need(index < renderer.sharedMaterials.Length, "Missing renderer slot.");
                Unique(TransactionId(renderer) + "/slot/" + index);
                Before("material", Describe(renderer.sharedMaterials[index]));
            }
            else
            {
                var key = Text((JObject)a["target"], "$ref");
                Need(rendererSlots.TryGetValue(key, out var slots) && index < slots, "Missing planned renderer slot.");
                Unique(key + "/slot/" + index);
            }
            Apply(() =>
            {
                var renderer = ResolveRenderer();
                var slots = renderer.sharedMaterials;
                Undo.RecordObject(renderer, Label);
                slots[index] = material();
                renderer.sharedMaterials = slots;
                PrefabUtility.RecordPrefabInstancePropertyModifications(renderer);
            });
            Verify(() => Need(ResolveRenderer().sharedMaterials[index] == material(), "Material slot mismatch."));
        }

        void PlanCurve(JObject a)
        {
            Fields(a, "root", "path", "curves");
            var path = GeneratedAssetPaths.ValidateNewAssetPath(Text(a, "path"));
            Need(path.EndsWith(".anim", StringComparison.OrdinalIgnoreCase), "Expected .anim.");
            var root = Target<GameObject>(a["root"])();
            Need(root, "Curve root must exist.");
            var clip = AssetDatabase.LoadAssetAtPath<AnimationClip>(path);
            var isNew = !clip;
            Need(isNew || !EditorUtility.IsDirty(clip), "Clip has unsaved changes.");
            Track(path, isNew);
            var curves = new Dictionary<EditorCurveBinding, AnimationCurve>();
            var old = clip ? AnimationUtility.GetCurveBindings(clip) : Array.Empty<EditorCurveBinding>();
            foreach (JObject item in (JArray)a["curves"])
            {
                Fields(item, "path", "type", "property", "keys");
                var name = Text(item, "type");
                var type = name == "GameObject" || name == "UnityEngine.GameObject" ? typeof(GameObject) : ComponentCrudCore.ResolveComponentType(name);
                var binding = EditorCurveBinding.FloatCurve((string)item["path"] ?? "", type, Text(item, "property"));
                UnityAnimationCurveBatch.ValidateBinding(binding, curves.Keys, old, true);
                Need(AnimationUtility.GetAnimatedObject(root, binding), "Missing curve target: " + binding.path);
                var keys = ((JArray)item["keys"]).Select(k => new Keyframe((float)k["time"], (float)k["value"])).ToArray();
                Need(keys.Length > 0 && keys.Select(k => k.time).Distinct().Count() == keys.Length, "Invalid curve keys.");
                if (clip)
                {
                    var previous = AnimationUtility.GetEditorCurve(clip, binding);
                    if (previous != null) Before(binding.path + "/" + binding.propertyName, WriteAnimationCurveTool.DescribeCurveForBatch(previous));
                }
                curves.Add(binding, new AnimationCurve(keys));
            }
            Need(curves.Count > 0, "Missing curves.");
            Apply(() =>
            {
                if (isNew) clip = new AnimationClip { name = Path.GetFileNameWithoutExtension(path) };
                else Undo.RegisterCompleteObjectUndo(clip, Label);
                Save(path, clip, isNew);
                foreach (var pair in curves) AnimationUtility.SetEditorCurve(clip, pair.Key, pair.Value);
            });
            Verify(() =>
            {
                foreach (var pair in curves)
                {
                    var actual = AnimationUtility.GetEditorCurve(clip, pair.Key);
                    Need(actual != null && actual.keys.Select(k => (k.time, k.value)).SequenceEqual(pair.Value.keys.Select(k => (k.time, k.value))),
                        "Curve readback mismatch: " + pair.Key.path);
                }
            });
            Output("clip", typeof(AnimationClip), () => clip);
        }
    }
}
