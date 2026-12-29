using System;
using System.Collections.Generic;
using System.Linq;
using UnityEditor;
using UnityEngine;
using UnityEditor.Animations;

namespace VRCForge.Editor
{
    public static partial class BlendshapeDriverScanner
    {
        private static object[] ScanClips(Transform root, IEnumerable<SelectedRenderer> selectedRenderers,
            HashSet<string> rendererFilter, HashSet<string> shapeFilter, HashSet<string> clipPaths, int offset,
            List<object> unreadable, HashSet<(string rendererPath, string blendshapeName)> unresolved, out bool truncated,
            List<object> sources = null)
        {
            var renderers = selectedRenderers.ToLookup(item => item.Path, StringComparer.Ordinal);
            var controllers = new List<ControllerSource>();
            var hasAvatarDescriptor = false;
            foreach (var descriptor in ComponentsByName(root, "VRCAvatarDescriptor"))
            {
                hasAvatarDescriptor = true;
                using var serialized = new SerializedObject(descriptor);
                var layers = serialized.FindProperty("baseAnimationLayers");
                if (layers?.isArray != true)
                {
                    Unreadable(unreadable, "FX", ComponentCrudCore.GetHierarchyPath(descriptor.transform), "baseAnimationLayers");
                    continue;
                }
                for (var i = 0; i < layers.arraySize; i++)
                {
                    var layer = layers.GetArrayElementAtIndex(i);
                    var type = ReadEnum(layer.FindPropertyRelative("type"));
                    if (type == null)
                    {
                        Unreadable(unreadable, "FX", ComponentCrudCore.GetHierarchyPath(descriptor.transform), "baseAnimationLayers.type");
                        continue;
                    }
                    if (!string.Equals(type, "FX", StringComparison.OrdinalIgnoreCase)) continue;
                    var animation = layer.FindPropertyRelative("animatorController");
                    if (animation?.propertyType != SerializedPropertyType.ObjectReference)
                        Unreadable(unreadable, "FX", ComponentCrudCore.GetHierarchyPath(descriptor.transform), "baseAnimationLayers.animatorController");
                    else if (animation.objectReferenceValue is RuntimeAnimatorController controller)
                        controllers.Add(new ControllerSource { Controller = controller, Owner = descriptor, BindingBasePath = RelativePath(root, descriptor.transform) });
                }
            }
            if (!hasAvatarDescriptor)
                foreach (var animator in root.GetComponentsInChildren<Animator>(true))
                    if (animator.runtimeAnimatorController != null)
                        controllers.Add(new ControllerSource { Controller = animator.runtimeAnimatorController, Owner = animator,
                            BindingBasePath = RelativePath(root, animator.transform) });
            foreach (var component in ComponentsByName(root, "ModularAvatarMergeAnimator"))
            {
                using var serialized = new SerializedObject(component);
                var property = serialized.FindProperty("animator");
                var layer = ReadEnum(serialized.FindProperty("layerType"));
                var componentPath = ComponentCrudCore.GetHierarchyPath(component.transform);
                if (layer == null || property?.propertyType != SerializedPropertyType.ObjectReference)
                {
                    Unreadable(unreadable, "ModularAvatarMergeAnimator", componentPath, "layerType or animator");
                    continue;
                }
                if (!string.Equals(layer, "FX", StringComparison.OrdinalIgnoreCase)
                    || !(property.objectReferenceValue is RuntimeAnimatorController controller)) continue;
                var mode = ReadEnum(serialized.FindProperty("pathMode"));
                var relativeRootProperty = mode == "Relative" ? serialized.FindProperty("relativePathRoot.referencePath") : null;
                if (mode != "Absolute" && relativeRootProperty?.propertyType != SerializedPropertyType.String)
                {
                    Unreadable(unreadable, "ModularAvatarMergeAnimator", componentPath, "pathMode or relativePathRoot");
                    continue;
                }
                var relativeRoot = mode == "Relative" ? ResolveObject(root, serialized.FindProperty("relativePathRoot")) : null;
                if (mode == "Relative" && relativeRoot == null && !string.IsNullOrEmpty(relativeRootProperty.stringValue))
                {
                    Unreadable(unreadable, "ModularAvatarMergeAnimator", componentPath, "unresolved relativePathRoot");
                    continue;
                }
                var bindingBasePath = mode == "Absolute"
                    ? "" : RelativePath(root, relativeRoot != null ? relativeRoot.transform : component.transform);
                controllers.Add(new ControllerSource { Controller = controller, Owner = component, BindingBasePath = bindingBasePath });
            }

            var output = new List<object>();
            var matched = 0;
            var seenPaths = new HashSet<string>(StringComparer.Ordinal);
            foreach (var group in controllers.GroupBy(item => (item.Controller, item.BindingBasePath)))
            {
                var source = group.First();
                var controller = source.Controller;
                while (controller is AnimatorOverrideController overrides) controller = overrides.runtimeAnimatorController;
                if (!(controller is AnimatorController animatorController))
                {
                    Unreadable(unreadable, "FX", AssetDatabase.GetAssetPath(source.Controller), "controller layers");
                    continue;
                }
                var layers = animatorController.layers;
                for (var index = 0; index < layers.Length; index++)
                {
                    var layer = layers[index];
                    var sync = layer.syncedLayerIndex;
                    var machine = sync < 0 ? layer.stateMachine : sync < layers.Length ? layers[sync].stateMachine : null;
                    if (machine == null)
                    {
                        Unreadable(unreadable, "FX", layer.name, "state machine");
                        continue;
                    }
                    ILookup<AnimatorState, object> transitions = null;
                    foreach (var (state, parent, path) in States(machine, layer.name))
                    {
                        var motion = sync < 0 ? state.motion : animatorController.GetStateEffectiveMotion(state, index);
                        foreach (var (clip, branch) in Clips(motion, Array.Empty<object>()))
                        {
                            var effectiveClip = EffectiveClip(source.Controller, clip);
                            if (effectiveClip == null) continue;
                            var clipPath = AssetDatabase.GetAssetPath(effectiveClip);
                            if (!Matches(clipPaths, clipPath)) continue;
                            seenPaths.Add(clipPath);
                            var bindings = AnimationUtility.GetCurveBindings(effectiveClip);
                            int? sourceIndex = null;
                            foreach (var binding in bindings)
                            {
                                if (binding.type != typeof(SkinnedMeshRenderer)
                                    || !binding.propertyName.StartsWith("blendShape.", StringComparison.OrdinalIgnoreCase)) continue;
                                var relative = CombineRelativePath(source.BindingBasePath, binding.path);
                                var rendererPath = JoinPath(root, relative);
                                var name = binding.propertyName.Substring("blendShape.".Length);
                                if (!Matches(rendererFilter, rendererPath) || !Matches(shapeFilter, name)) continue;
                                if (!binding.propertyName.StartsWith("blendShape.", StringComparison.Ordinal))
                                {
                                    Unreadable(unreadable, "FX", rendererPath, binding.propertyName + " (property case mismatch)");
                                    continue;
                                }
                                var target = ResolveBinding(root, binding, relative);
                                if (target == null || !renderers[rendererPath].Any(item => item.Renderer == target)
                                    || target.sharedMesh == null || target.sharedMesh.GetBlendShapeIndex(name) < 0)
                                {
                                    if (unresolved.Add((rendererPath, name)))
                                        Unreadable(unreadable, "FX", rendererPath, binding.propertyName);
                                    continue;
                                }
                                var curve = AnimationUtility.GetEditorCurve(effectiveClip, binding);
                                if (curve == null || curve.length == 0)
                                {
                                    Unreadable(unreadable, "FX", clipPath, binding.path + ":" + binding.propertyName);
                                    continue;
                                }
                                if (matched++ < offset) continue;
                                if (output.Count == FxClipPageSize) { truncated = true; return output.ToArray(); }
                                if (sources != null && !sourceIndex.HasValue)
                                {
                                    transitions ??= Incoming(machine, layer.name).ToLookup(row => row.target, row => row.fact);
                                    sourceIndex = sources.Count;
                                    sources.Add(new
                                    {
                                        controllerPath = AssetDatabase.GetAssetPath(source.Controller),
                                        controllerName = source.Controller.name, controllerKey = EngramFacts.Key(source.Controller),
                                        owners = group.Select(item => new { path = ComponentCrudCore.GetHierarchyPath(item.Owner.transform),
                                            type = item.Owner.GetType().Name, componentKey = EngramFacts.Key(item.Owner) }).ToArray(),
                                        bindingBasePath = source.BindingBasePath, layerIndex = index, layerName = layer.name,
                                        statePath = path, stateKey = EngramFacts.Key(state), state.writeDefaultValues,
                                        isMachineDefault = parent.defaultState == state, blendTreeBranch = branch,
                                        incomingTransitions = transitions[state].ToArray(),
                                        clipPath, clipName = effectiveClip.name, clipKey = EngramFacts.Key(effectiveClip),
                                        sharedBindings = bindings.Concat(AnimationUtility.GetObjectReferenceCurveBindings(effectiveClip))
                                            .Select(b => SharedBinding(root, source.BindingBasePath, b)).ToArray()
                                    });
                                }
                                var values = SampleCurve(curve);
                                output.Add(new
                                {
                                    sourceIndex, layerName = layer.name, stateName = state.name, motionTimeParameter = TimeParameter(state),
                                    clipPath, clipName = effectiveClip.name, rendererPath, blendshapeName = name,
                                    rendererKey = EngramFacts.Key(target), componentIndex = Array.IndexOf(target.GetComponents<SkinnedMeshRenderer>(), target),
                                    binding.propertyName,
                                    curveKeys = sources == null ? null : curve.keys.Select(key => new
                                    {
                                        key.time, key.value, key.inTangent, key.outTangent, key.inWeight, key.outWeight,
                                        weightedMode = key.weightedMode.ToString()
                                    }).ToArray(),
                                    minValue = values.Min(), maxValue = values.Max(),
                                    rangeBasis = "sampled_curve_at_key_times_and_16_subdivisions_per_segment"
                                });
                            }
                        }
                    }
                }
            }
            foreach (var missing in clipPaths.Except(seenPaths, StringComparer.Ordinal))
                Unreadable(unreadable, "FX", missing, "clip not found in scanned controllers");
            truncated = false;
            return output.ToArray();
        }

        private static AnimationClip EffectiveClip(RuntimeAnimatorController controller, AnimationClip clip)
        {
            var chain = new List<AnimatorOverrideController>();
            while (controller is AnimatorOverrideController overrides)
            {
                chain.Add(overrides);
                controller = overrides.runtimeAnimatorController;
            }
            var effective = clip;
            for (var i = chain.Count - 1; i >= 0; i--)
            {
                var replacements = new List<KeyValuePair<AnimationClip, AnimationClip>>();
                chain[i].GetOverrides(replacements);
                var replacement = replacements.FirstOrDefault(pair => pair.Key == effective);
                if (replacement.Key != null && replacement.Value != null) effective = replacement.Value;
            }
            return effective;
        }

        private static float[] SampleCurve(AnimationCurve curve)
        {
            var values = new List<float>();
            var keys = curve.keys;
            values.AddRange(keys.Select(key => key.value));
            for (var segment = 0; segment + 1 < keys.Length; segment++)
                for (var step = 1; step < 16; step++)
                    values.Add(curve.Evaluate(Mathf.Lerp(keys[segment].time, keys[segment + 1].time, step / 16f)));
            return values.ToArray();
        }

        private static SkinnedMeshRenderer ResolveBinding(Transform root, EditorCurveBinding binding, string path)
        {
            binding.path = path;
            return AnimationUtility.GetAnimatedObject(root.gameObject, binding) as SkinnedMeshRenderer;
        }

        private static object SharedBinding(Transform root, string basePath, EditorCurveBinding binding)
        {
            var path = CombineRelativePath(basePath, binding.path);
            binding.path = path;
            var animated = binding.type == null ? null : AnimationUtility.GetAnimatedObject(root.gameObject, binding);
            var target = animated as SkinnedMeshRenderer;
            return new
            {
                objectPath = JoinPath(root, path), componentType = binding.type?.FullName, binding.propertyName,
                targetKey = animated == null ? null : EngramFacts.Key(animated),
                componentIndex = target == null ? (int?)null : Array.IndexOf(target.GetComponents<SkinnedMeshRenderer>(), target)
            };
        }

        private static IEnumerable<(AnimatorState state, AnimatorStateMachine parent, string path)> States(
            AnimatorStateMachine machine, string path)
        {
            foreach (var child in machine.states)
                if (child.state != null) yield return (child.state, machine, path + "/" + child.state.name);
            foreach (var child in machine.stateMachines)
                if (child.stateMachine != null)
                    foreach (var state in States(child.stateMachine, path + "/" + child.stateMachine.name)) yield return state;
        }

        private static IEnumerable<(AnimatorState target, object fact)> Incoming(AnimatorStateMachine machine, string path)
        {
            IEnumerable<(AnimatorState, object)> Read(IEnumerable<AnimatorTransitionBase> transitions, string kind, string from)
            {
                foreach (var transition in transitions)
                {
                    if (transition == null || transition.destinationState == null) continue;
                    var timed = transition as AnimatorStateTransition;
                    yield return (transition.destinationState, new
                    {
                        sourceKind = kind, sourcePath = from, transition.mute, transition.solo,
                        hasExitTime = timed?.hasExitTime, exitTime = timed?.exitTime,
                        conditions = transition.conditions.Select(c => new { c.parameter, mode = c.mode.ToString(), c.threshold }).ToArray()
                    });
                }
            }
            foreach (var row in Read(machine.anyStateTransitions, "any_state", path)) yield return row;
            foreach (var row in Read(machine.entryTransitions, "entry", path)) yield return row;
            foreach (var child in machine.states)
                if (child.state != null)
                    foreach (var row in Read(child.state.transitions, "state", path + "/" + child.state.name)) yield return row;
            foreach (var child in machine.stateMachines)
            {
                if (child.stateMachine == null) continue;
                var nested = path + "/" + child.stateMachine.name;
                foreach (var row in Read(machine.GetStateMachineTransitions(child.stateMachine), "state_machine", nested)) yield return row;
                foreach (var row in Incoming(child.stateMachine, nested)) yield return row;
            }
        }

        private static IEnumerable<(AnimationClip clip, object[] branch)> Clips(Motion motion, object[] branch)
        {
            if (motion is AnimationClip clip) { yield return (clip, branch); yield break; }
            if (!(motion is BlendTree tree)) yield break;
            foreach (var child in tree.children)
            {
                var step = new { tree.name, blendType = tree.blendType.ToString(), tree.blendParameter, tree.blendParameterY,
                    child.threshold, child.directBlendParameter };
                foreach (var nested in Clips(child.motion, branch.Concat(new object[] { step }).ToArray())) yield return nested;
            }
        }

        private static string TimeParameter(AnimatorState state) =>
            state.timeParameterActive ? state.timeParameter : "";
    }
}
