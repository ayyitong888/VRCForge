using System;
using System.Collections.Generic;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.Animations;
using UnityEngine;
using Object = UnityEngine.Object;

namespace VRCForge.Editor
{
    internal static class EngramFacts
    {
        internal static string Persistent(Object obj)
        {
            if (!obj) return null;
            var key = GlobalObjectId.GetGlobalObjectIdSlow(obj);
            return key.targetObjectId == 0 || key.assetGUID.Empty() ? null : key.ToString();
        }

        internal static string Key(Object obj) => Persistent(obj) ?? "live:" + EngramJournal.Live(obj);
        internal static void Issue(JObject node, string kind, string field)
        {
            var issues = (JArray)node["issues"];
            if (issues.Count < 64) issues.Add(new JArray(kind, field));
            else node["partial"] = true;
        }

        internal static void Edge(JObject node, string kind, Object obj, string field)
        {
            var edges = (JArray)node["edges"];
            if (edges.Count >= 256) { node["partial"] = true; return; }
            edges.Add(new JArray(kind, Key(obj), field, EngramJournal.Live(obj)));
        }

        internal static JObject Read(Object item)
        {
            if (!(item is GameObject || item is Component || item is Material ||
                item is AnimationClip || item is AnimatorController || item is ScriptableObject)) return null;
            var path = AssetDatabase.GetAssetPath(item);
            var scene = !EditorUtility.IsPersistent(item);
            var node = new JObject
            {
                ["id"] = EngramJournal.Live(item), ["goid"] = Persistent(item), ["type"] = item.GetType().FullName,
                ["dirty"] = EditorUtility.GetDirtyCount(item), ["scene"] = scene, ["edges"] = new JArray(),
                ["issues"] = new JArray(), ["watch"] = new JArray(), ["assets"] = new JArray()
            };
            var controllers = new HashSet<AnimatorController>();
            if (item is GameObject go && scene)
            {
                node["path"] = AvatarPrimitiveCrudCore.GetTransformPath(go.transform);
                for (var t = go.transform; t; t = t.parent)
                {
                    ((JArray)node["watch"]).Add(EngramJournal.Live(t));
                    ((JArray)node["watch"]).Add(EngramJournal.Live(t.gameObject));
                }
                foreach (var c in go.GetComponents<Component>())
                {
                    if (!c) { Issue(node, "missing_component", ""); continue; }
                    Edge(node, "component", c, c.GetType().FullName);
                    if (c is Renderer renderer)
                    {
                        var slots = renderer.sharedMaterials;
                        for (var i = 0; i < slots.Length; i++)
                            if (slots[i]) Edge(node, "material", slots[i], i.ToString());
                            else Issue(node, "empty_material_slot", Key(renderer) + ":" + i);
                    }
                    if (!(c is Transform)) References(node, c, controllers);
                }
                EngramJournal.World?.Invoke(go, node);
            }
            else
            {
                node["path"] = path;
                if (!string.IsNullOrEmpty(path))
                {
                    node["hash"] = AssetDatabase.GetAssetDependencyHash(path).ToString();
                    foreach (var dependency in AssetDatabase.GetDependencies(path, false))
                    {
                        if (((JArray)node["assets"]).Count >= 256) { node["partial"] = true; break; }
                        ((JArray)node["assets"]).Add(dependency);
                    }
                }
                if (item is AnimatorController controller) controllers.Add(controller);
                else if (item is AnimationClip clip) Curves(node, clip, null);
                else References(node, item, controllers);
            }
            foreach (var ctrl in controllers)
            {
                ((JArray)node["assets"]).Add(AssetDatabase.GetAssetPath(ctrl));
                ((JArray)node["watch"]).Add(EngramJournal.Live(ctrl));
                var modes = new HashSet<bool>();
                var pending = new Stack<AnimatorStateMachine>(ctrl.layers.Select(l => l.stateMachine));
                var seen = new HashSet<AnimatorStateMachine>();
                while (pending.Count > 0)
                {
                    var machine = pending.Pop();
                    if (!machine || !seen.Add(machine)) continue;
                    foreach (var s in machine.states)
                        if (s.state) modes.Add(s.state.writeDefaultValues);
                    foreach (var child in machine.stateMachines) pending.Push(child.stateMachine);
                }
                if (modes.Count > 1) Issue(node, "mixed_write_defaults", Key(ctrl));
                foreach (var clip in ctrl.animationClips.Distinct())
                {
                    if ((bool?)node["partial"] == true) break;
                    if (clip) Curves(node, clip, scene ? item as GameObject : null);
                }
            }
            return node;
        }

        private static void References(JObject node, Object source, HashSet<AnimatorController> controllers)
        {
            using var serialized = new SerializedObject(source);
            var it = serialized.GetIterator();
            var visit = true;
            var managed = new HashSet<long>();
            for (var count = 0; it.Next(visit); count++)
            {
                if (count >= 8192) { node["partial"] = true; break; }
                visit = it.propertyType == SerializedPropertyType.Generic ||
                    (it.propertyType == SerializedPropertyType.ManagedReference && managed.Add(it.managedReferenceId));
                if (it.propertyType != SerializedPropertyType.ObjectReference) continue;
                var target = it.objectReferenceValue;
                if (!target) continue;
                if (target is AnimatorController ctrl) controllers.Add(ctrl);
                Edge(node, "reference", target, it.propertyPath);
            }
        }

        private static void Curves(JObject node, AnimationClip clip, GameObject root)
        {
            var source = Key(clip);
            var assets = (JArray)node["assets"];
            assets.Add(AssetDatabase.GetAssetPath(clip));
            ((JArray)node["watch"]).Add(EngramJournal.Live(clip));
            foreach (var binding in AnimationUtility.GetCurveBindings(clip)
                .Concat(AnimationUtility.GetObjectReferenceCurveBindings(clip)))
            {
                var edges = (JArray)node["edges"];
                if (edges.Count >= 256) { node["partial"] = true; break; }
                if (binding.type == null) { node["partial"] = true; continue; }
                var property = binding.path + "|" + binding.type.FullName + "|" + binding.propertyName;
                var target = root ? AnimationUtility.GetAnimatedObject(root, binding) : null;
                if (root && !target)
                {
                    if (!string.IsNullOrEmpty(binding.path) && !root.transform.Find(binding.path))
                        Issue(node, "unresolved_curve_path", property);
                    continue;
                }
                edges.Add(new JArray("drives", target ? Key(target) : null, property,
                    target ? EngramJournal.Live(target) : null, source));
            }
        }
    }
}
