using System;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;

namespace VRCForge.Editor
{
    public static partial class BlendshapeDriverScanner
    {
        private static JArray ReadPoseWeights(IEnumerable<SelectedRenderer> renderers, HashSet<string> shapeFilter)
        {
            var rows = new JArray();
            foreach (var item in renderers)
            {
                var mesh = item.Renderer.sharedMesh;
                var rendererKey = EngramFacts.Key(item.Renderer);
                for (var index = 0; index < mesh.blendShapeCount; index++)
                {
                    var name = mesh.GetBlendShapeName(index);
                    if (!Matches(shapeFilter, name)) continue;
                    var weight = item.Renderer.GetBlendShapeWeight(index);
                    var finite = !float.IsNaN(weight) && !float.IsInfinity(weight);
                    rows.Add(JObject.FromObject(new
                    {
                        rendererPath = item.Path, componentIndex = item.ComponentIndex, rendererKey,
                        blendshapeIndex = index, blendshapeName = name,
                        currentWeight = finite ? (float?)weight : null, observed = finite
                    }));
                }
            }
            return rows;
        }

        private static object MeshSample(SelectedRenderer item, HashSet<string> filter)
        {
            var renderer = item.Renderer;
            var mesh = renderer.sharedMesh;
            var ancestors = new List<object>();
            for (var parent = renderer.transform.parent; parent != null; parent = parent.parent)
                ancestors.Add(new { path = ComponentCrudCore.GetHierarchyPath(parent), parent.gameObject.activeSelf });
            return new
            {
                rendererPath = item.Path, componentIndex = item.ComponentIndex,
                rendererKey = EngramFacts.Key(renderer), renderer.enabled, renderer.gameObject.activeSelf,
                renderer.gameObject.activeInHierarchy, renderer.forceRenderingOff,
                shadowCastingMode = renderer.shadowCastingMode.ToString(), ancestors,
                rootBonePath = renderer.rootBone == null ? null : ComponentCrudCore.GetHierarchyPath(renderer.rootBone),
                meshName = mesh.name, meshPath = AssetDatabase.GetAssetPath(mesh), meshKey = EngramFacts.Key(mesh),
                mesh.vertexCount, mesh.subMeshCount, mesh.blendShapeCount,
                subMeshes = Enumerable.Range(0, mesh.subMeshCount).Select(index => new
                {
                    index, topology = mesh.GetTopology(index).ToString(), indexCount = mesh.GetIndexCount(index)
                }).ToArray(),
                missingBlendshapeNames = filter.Where(name => mesh.GetBlendShapeIndex(name) < 0)
                    .OrderBy(name => name, StringComparer.Ordinal).ToArray()
            };
        }

        private static JObject ReadSample(SelectedRenderer[] renderers, HashSet<string> filter, JArray weights)
        {
            return new JObject
            {
                ["observed"] = renderers.Length > 0, ["capturedAt"] = DateTimeOffset.UtcNow.ToString("o"),
                ["weights"] = weights,
                ["nonZero"] = new JArray(weights.Where(row => (bool)row["observed"] && (float)row["currentWeight"] != 0f)),
                ["meshes"] = JArray.FromObject(renderers.Select(item => MeshSample(item, filter)))
            };
        }

        private static object AuthorPrefab(SelectedRenderer item, HashSet<string> filter)
        {
            // The corresponding prefab can itself be a variant. Going back to the base model
            // would silently discard author overrides in the prefab used for this instance.
            var source = PrefabUtility.GetCorrespondingObjectFromSource(item.Renderer);
            var path = source != null ? AssetDatabase.GetAssetPath(source) : null;
            if (source == null || source.sharedMesh == null || string.IsNullOrEmpty(path))
                return new { rendererPath = item.Path, componentIndex = item.ComponentIndex, observed = false,
                    assetPath = path, reason = source == null ? "no_corresponding_prefab" : "source_mesh_or_asset_unavailable" };
            var original = SelectRenderer(source);
            var names = filter.Count != 0 ? filter : new HashSet<string>(ShapeNames(item), StringComparer.Ordinal);
            return new
            {
                rendererPath = item.Path, componentIndex = item.ComponentIndex, observed = true, assetPath = path,
                mesh = MeshSample(original, names), weights = ReadPoseWeights(new[] { original }, filter)
            };
        }

        private static JObject RecordDefaultPose(JObject identity, JObject snapshot, SelectedRenderer[] renderers, HashSet<string> filter)
        {
            snapshot["identity"] = identity;
            snapshot["authorPrefabs"] = JArray.FromObject(renderers.Select(item => AuthorPrefab(item, filter)));
            SessionState.SetString(DefaultPoseKey, snapshot.ToString(Newtonsoft.Json.Formatting.None));
            return snapshot;
        }

        private static JObject ReadDefaultPose(JObject identity)
        {
            var prior = SessionState.GetString(DefaultPoseKey, "");
            if (!string.IsNullOrEmpty(prior))
            {
                var snapshot = JObject.Parse(prior);
                if (snapshot["weights"] is JArray && JToken.DeepEquals(snapshot["identity"], identity)) return snapshot;
            }
            return new JObject { ["observed"] = false, ["reason"] = "matching_edit_sample_unavailable" };
        }

        private static JObject ProcessingObservation(Transform root)
        {
            // A tag may be attached before processing. Even a completed NDMF pass may stop
            // before optimization, so report just the flag on this exact live root.
            var marker = root.GetComponents<Component>().FirstOrDefault(component =>
                component != null && component.GetType().FullName == "nadena.dev.ndmf.runtime.AlreadyProcessedTag");
            var field = marker?.GetType().GetField("processingCompleted",
                BindingFlags.Instance | BindingFlags.NonPublic | BindingFlags.Public);
            if (field?.GetValue(marker) is bool completed)
                return new JObject { ["observed"] = true, ["processingCompleted"] = completed };
            return new JObject { ["observed"] = false, ["reason"] = marker == null ? "no_root_marker" : "flag_unavailable" };
        }

        private static JArray ObservePlayBindings(Transform root, SelectedRenderer[] renderers, JArray pose, List<object> unreadable)
        {
            var targets = renderers.ToDictionary(item => item.Renderer, item => item.Path);
            var active = new HashSet<(string path, string shape)>(pose.Select(row =>
                ((string)row["rendererPath"], (string)row["blendshapeName"])));
            var result = new JArray();
            var observed = false;
            foreach (var animator in root.GetComponentsInChildren<Animator>(false))
            {
                if (!animator.isActiveAndEnabled || !animator.isInitialized) continue;
                observed = true;
                var animatorPath = ComponentCrudCore.GetHierarchyPath(animator.transform);
                List<UnityEngine.Animations.AnimatorControllerPlayable> controllers;
                try { controllers = RuntimeObservation.Controllers(animator); }
                catch (InvalidOperationException) { controllers = null; }
                if (controllers == null)
                {
                    for (var layer = 0; layer < animator.layerCount; layer++)
                        AddPlayLayer(animator, animatorPath, null, animator.GetLayerName(layer), animator.GetLayerWeight(layer),
                            animator.GetCurrentAnimatorClipInfo(layer), animator.GetNextAnimatorClipInfo(layer), targets, active, result);
                    if (animator.layerCount == 0)
                        Unreadable(unreadable, "playAnimator", animatorPath, "controller layers");
                    continue;
                }
                for (var slot = 0; slot < controllers.Count; slot++)
                {
                    var controller = controllers[slot];
                    for (var layer = 0; layer < controller.GetLayerCount(); layer++)
                        AddPlayLayer(animator, animatorPath, slot, controller.GetLayerName(layer), controller.GetLayerWeight(layer),
                            controller.GetCurrentAnimatorClipInfo(layer), controller.GetNextAnimatorClipInfo(layer), targets, active, result);
                }
            }
            if (!observed && active.Count > 0) Unreadable(unreadable, "playAnimator", ComponentCrudCore.GetHierarchyPath(root), "no initialized active animator");
            return result;
        }

        internal static void AddPlayLayer(Animator animator, string animatorPath, int? controllerIndex,
            string layerName, float layerWeight, AnimatorClipInfo[] current, AnimatorClipInfo[] next,
            Dictionary<SkinnedMeshRenderer, string> targets, HashSet<(string path, string shape)> active, JArray result, bool includeCurve = false)
        {
            foreach (var sample in current.Select(value => (value, phase: "current"))
                .Concat(next.Select(value => (value, phase: "transition"))))
            {
                var clip = sample.value.clip;
                if (clip == null || sample.value.weight <= 0) continue;
                foreach (var binding in AnimationUtility.GetCurveBindings(clip))
                {
                    if (binding.type != typeof(SkinnedMeshRenderer) || !binding.propertyName.StartsWith("blendShape.", StringComparison.Ordinal)) continue;
                    var renderer = AnimationUtility.GetAnimatedObject(animator.gameObject, binding) as SkinnedMeshRenderer;
                    var shape = binding.propertyName.Substring("blendShape.".Length);
                    if (renderer == null || !targets.TryGetValue(renderer, out var path) || !active.Contains((path, shape))) continue;
                    result.Add(JObject.FromObject(new { rendererPath = path, blendshapeName = shape, animatorPath,
                        componentIndex = Array.IndexOf(renderer.GetComponents<SkinnedMeshRenderer>(), renderer),
                        binding.propertyName, clipKey = EngramFacts.Key(clip),
                        controllerIndex, layerName, layerWeight, sample.phase, clipName = clip.name,
                        clipPath = AssetDatabase.GetAssetPath(clip), clipWeight = sample.value.weight }));
                    if (includeCurve)
                    {
                        var curve = AnimationUtility.GetEditorCurve(clip, binding);
                        if (curve != null && curve.length > 0)
                        {
                            var keys = curve.keys;
                            result.Last["curveKeys"] = JObject.FromObject(new { count = keys.Length,
                                minValue = keys.Min(key => key.value), maxValue = keys.Max(key => key.value) });
                        }
                    }
                }
            }
        }
    }
}
