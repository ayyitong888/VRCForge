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
            => ((JArray)node["issues"]).Add(new JArray(kind, field));

        internal static void Edge(JObject node, string kind, Object obj, string field)
            => ((JArray)node["edges"]).Add(new JArray(kind, Key(obj), field, EngramJournal.Live(obj)));

        internal static JObject Node(Object item, string path, string hash)
        {
            var scene = !EditorUtility.IsPersistent(item);
            var go = item as GameObject ?? (item as Component)?.gameObject;
            var node = new JObject
            {
                ["id"] = EngramJournal.Live(item), ["goid"] = Persistent(item), ["type"] = item.GetType().FullName,
                ["dirty"] = EditorUtility.IsDirty(item) ? EditorUtility.GetDirtyCount(item) : 0,
                ["scene"] = scene, ["edges"] = new JArray(), ["issues"] = new JArray(),
                ["watch"] = new JArray(), ["assets"] = new JArray(), ["path"] = path
            };
            if (go)
            {
                node["gameObjectPath"] = AvatarPrimitiveCrudCore.GetTransformPath(go.transform);
                if (scene)
                {
                    node["path"] = node["gameObjectPath"];
                    node["scenePath"] = go.scene.path;
                    for (var t = go.transform; t; t = t.parent)
                    {
                        ((JArray)node["watch"]).Add(EngramJournal.Live(t));
                        ((JArray)node["watch"]).Add(EngramJournal.Live(t.gameObject));
                    }
                    var source = PrefabUtility.GetCorrespondingObjectFromSource(item);
                    if (source) Edge(node, "prefab", source, AssetDatabase.GetAssetPath(source));
                }
            }
            if (!scene && !string.IsNullOrEmpty(path))
            {
                node["hash"] = hash ?? AssetDatabase.GetAssetDependencyHash(path).ToString();
                if (AssetDatabase.IsMainAsset(item))
                    node["assets"] = new JArray(AssetDatabase.GetDependencies(path, false));
            }
            return node;
        }

        internal static JObject Read(Object item, string path = null, string hash = null)
        {
            if (!(item is GameObject || item is Component || item is Material || item is AnimationClip ||
                item is RuntimeAnimatorController || item is ScriptableObject || item is Mesh)) return null;
            var node = Node(item, path ?? AssetDatabase.GetAssetPath(item), hash);
            if (item is GameObject go)
            {
                foreach (var c in go.GetComponents<Component>())
                {
                    if (!c) { Issue(node, "missing_component", ""); continue; }
                    Edge(node, "component", c, c.GetType().FullName);
                    if (c.GetType().Name == "VRCAvatarDescriptor")
                        node["root"] = node["avatarPath"] = (string)node["gameObjectPath"];
                }
            }
            else if (item is AnimatorController ctrl) Controller(node, ctrl);
            else if (item is AnimationClip clip) Curves(node, clip);
            else if (item is Mesh mesh) Shapes(node, mesh);
            else
            {
                if (item is Renderer renderer)
                {
                    var slots = renderer.sharedMaterials;
                    for (var i = 0; i < slots.Length; i++)
                        if (slots[i]) Edge(node, "material", slots[i], i.ToString());
                        else Issue(node, "empty_material_slot", Key(renderer) + ":" + i);
                    if (renderer is SkinnedMeshRenderer skin && skin.sharedMesh) Shapes(node, skin.sharedMesh);
                }
                if (item.GetType().FullName == "VRC.Udon.UdonBehaviour")
                {
                    node["root"] = (string)node["scenePath"] ?? (string)node["path"];
                    EngramJournal.World?.Invoke((Component)item, node);
                }
                EngramJournal.Avatar?.Invoke(item, node);
                References(node, item);
            }
            return node;
        }

        private static void Shapes(JObject node, Mesh mesh)
        {
            for (var i = 0; i < mesh.blendShapeCount; i++)
                Edge(node, "blendshape", mesh, mesh.GetBlendShapeName(i));
        }

        private static void Controller(JObject node, AnimatorController ctrl)
        {
            var modes = new HashSet<bool>();
            var pending = new Stack<AnimatorStateMachine>(ctrl.layers.Select(l => l.stateMachine));
            var seen = new HashSet<AnimatorStateMachine>();
            foreach (var parameter in ctrl.parameters)
                ((JArray)node["edges"]).Add(new JArray("parameter", Key(ctrl), parameter.name, null, parameter.type.ToString()));
            while (pending.Count > 0)
            {
                var machine = pending.Pop();
                if (!machine || !seen.Add(machine)) continue;
                foreach (var s in machine.states)
                {
                    if (!s.state) continue;
                    modes.Add(s.state.writeDefaultValues);
                    foreach (var transition in s.state.transitions)
                        if (transition)
                            foreach (var condition in transition.conditions)
                                Edge(node, "condition", s.state, condition.parameter);
                }
                foreach (var child in machine.stateMachines) pending.Push(child.stateMachine);
            }
            if (modes.Count > 1) Issue(node, "mixed_write_defaults", Key(ctrl));
            foreach (var clip in ctrl.animationClips.Distinct())
                if (clip) Edge(node, "clip", clip, AssetDatabase.GetAssetPath(clip));
        }

        private static void References(JObject node, Object source)
        {
            using var serialized = new SerializedObject(source);
            var it = serialized.GetIterator();
            var visit = true;
            var managed = new HashSet<long>();
            var plugin = source.GetType().Namespace;
            bool avatarFeature = plugin == "nadena.dev.modular_avatar.core" || plugin == "VF.Model";
            while (it.Next(visit))
            {
                visit = it.propertyType == SerializedPropertyType.Generic ||
                    (it.propertyType == SerializedPropertyType.ManagedReference && managed.Add(it.managedReferenceId));
                if (it.propertyType == SerializedPropertyType.ObjectReference)
                {
                    var target = it.objectReferenceValue;
                    if (target)
                    {
                        Edge(node, "reference", target, it.propertyPath);
                        var dependency = AssetDatabase.GetAssetPath(target);
                        if (!string.IsNullOrEmpty(dependency) && dependency != (string)node["path"])
                            ((JArray)node["assets"]).Add(dependency);
                    }
                }
                if (!avatarFeature) continue;
                var edges = (JArray)node["edges"];
                if (it.propertyType == SerializedPropertyType.ManagedReference && !string.IsNullOrEmpty(it.managedReferenceFullTypename))
                    edges.Add(new JArray("feature", Key(source), it.managedReferenceFullTypename.Split(' ').Last(), null));
                else if (it.propertyType == SerializedPropertyType.String && !string.IsNullOrEmpty(it.stringValue))
                {
                    if (it.name is "nameOrPrefix" or "remapTo" or "globalParam" or "driveGlobalParam")
                        edges.Add(new JArray("parameter", Key(source), it.stringValue, null, it.propertyPath));
                    else if (it.name is "Blendshape" or "LocalBlendshape" or "ShapeName" or "referencePath" or "name")
                        edges.Add(new JArray("binding", Key(source), it.stringValue, null, it.propertyPath));
                }
                else if (it.propertyType == SerializedPropertyType.Boolean && it.name is "Active" or "localOnly" or "matchAvatarWriteDefaults")
                    edges.Add(new JArray("binding", Key(source), it.propertyPath, null, it.boolValue));
                else if (it.propertyType == SerializedPropertyType.Enum && it.name is "mode" or "layerType" or "syncType" or "pathMode" or "ChangeType")
                    edges.Add(new JArray("binding", Key(source), it.propertyPath, null, it.intValue));
            }
        }

        private static void Curves(JObject node, AnimationClip clip)
        {
            var source = Key(clip);
            foreach (var binding in AnimationUtility.GetCurveBindings(clip)
                .Concat(AnimationUtility.GetObjectReferenceCurveBindings(clip)))
            {
                if (binding.type == null) { node["partial"] = true; continue; }
                var property = binding.path + "|" + binding.type.FullName + "|" + binding.propertyName;
                ((JArray)node["edges"]).Add(new JArray("drives", null, property, null, source));
            }
        }
    }
}
