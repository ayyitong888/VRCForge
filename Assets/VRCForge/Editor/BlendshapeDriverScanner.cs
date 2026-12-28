using System;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;
using UnityEditor.Animations;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    [VRCForgeCommand(
        toolId: "vrc_scan_blendshape_drivers",
        Access = VRCForgeCommandAccess.ReadOnly,
        Summary = "when-to-use: record non-zero blendshape weights on one exact avatar before entering Play Mode, then repeat the same scan in Play Mode to compare the retained edit sample with live weights and active animation bindings. Read author-declared sync alongside these facts. when-NOT-to-use: do not change assets or infer a mapping from names. Negative example: use vrc_inspect_blendshape_impact for bone and vertex evidence.")]
    public static class BlendshapeDriverScanner
    {
        public const string ToolName = "vrc_scan_blendshape_drivers";
        private const int FxClipPageSize = 2000;
        private const string DefaultPoseKey = "VRCForge.BlendshapeDriverScanner.DefaultPose";

        public class Parameters
        {
            [VRCForgeInput("Exact hierarchy path of the avatar root.", IsRequired = true)]
            public string avatarPath { get; set; }

            [VRCForgeInput("Optional exact renderer hierarchy paths to include.", IsRequired = false)]
            public string[] rendererPaths { get; set; }

            [VRCForgeInput("Optional exact blendshape names to include. Omit to inspect all names.", IsRequired = false)]
            public string[] blendshapeNames { get; set; }

            [VRCForgeInput("Optional exact project-relative AnimationClip asset paths. Other driver sources are still scanned.", IsRequired = false)]
            public string[] clipPaths { get; set; }

            [VRCForgeInput("Offset from nextFxClipOffset for the same query.", IsRequired = false)]
            public int? fxClipOffset { get; set; }
        }

        [Serializable]
        private sealed class ScanResult
        {
            public bool ok = true;
            public string avatarPath;
            public string scenePath;
            public string[] blendshapeNames;
            public RendererResult[] renderers;
            public object[] staticNonZero;
            public string observationMode;
            public JObject defaultPose;
            public JObject playPose;
            public object[] fxClipDrivers;
            public object[] unresolvedFxTargets;
            public bool fxClipDriversTruncated;
            public int fxClipOffset;
            public int? nextFxClipOffset;
            public string[] clipPaths;
            public object[] maShapeChangers;
            public object[] maBlendshapeSyncs;
            public object[] aaoMeshRemovers;
            public bool driverScanComplete;
            public object[] unreadableDriverSources;
            public object sameNamedShapeDriverCoverage;
        }

        [Serializable]
        private sealed class RendererResult
        {
            public string rendererPath;
            public int componentIndex;
            public string meshName;
            public int totalBlendshapeCount;
        }

        public static object HandleCommand(JObject args)
        {
            try
            {
                var parameters = (args ?? new JObject()).ToObject<Parameters>();
                var avatarPath = ComponentCrudCore.NormalizePath(parameters?.avatarPath);
                if (string.IsNullOrWhiteSpace(avatarPath))
                    return VRCForgeToolResult.Failed("An exact avatarPath hierarchy path is required.");
                var roots = Resources.FindObjectsOfTypeAll<Transform>()
                    .Where(item => item != null && item.gameObject.scene.IsValid()
                        && string.Equals(ComponentCrudCore.GetHierarchyPath(item), avatarPath, StringComparison.Ordinal))
                    .ToArray();
                if (roots.Length != 1)
                    return VRCForgeToolResult.Failed($"Expected exactly one scene avatar root at '{avatarPath}', found {roots.Length}.");

                var rendererFilter = new HashSet<string>((parameters.rendererPaths ?? Array.Empty<string>())
                    .Where(value => !string.IsNullOrWhiteSpace(value)).Select(ComponentCrudCore.NormalizePath), StringComparer.Ordinal);
                var shapeFilter = new HashSet<string>((parameters.blendshapeNames ?? Array.Empty<string>())
                    .Where(value => !string.IsNullOrWhiteSpace(value)), StringComparer.Ordinal);
                var clipPaths = new HashSet<string>(parameters.clipPaths ?? Array.Empty<string>(), StringComparer.Ordinal);
                var fxClipOffset = Math.Max(0, parameters.fxClipOffset ?? 0);
                var root = roots[0];
                var renderers = root.GetComponentsInChildren<SkinnedMeshRenderer>(true)
                    .Where(item => item != null && item.sharedMesh != null)
                    .Select(SelectRenderer)
                    .Where(item => rendererFilter.Count == 0 || rendererFilter.Contains(item.Path)).ToArray();
                if (rendererFilter.Count > 0 && renderers.Length != rendererFilter.Count)
                    return VRCForgeToolResult.Failed("Every requested rendererPath must identify a SkinnedMeshRenderer with a shared mesh under the avatarPath.");
                var unreadable = new List<object>();
                var unresolved = new HashSet<(string rendererPath, string blendshapeName)>();
                var clipDrivers = ScanClips(root, renderers, rendererFilter, shapeFilter, clipPaths, fxClipOffset, unreadable, unresolved, out var clipsTruncated);
                var fxCoverageComplete = clipPaths.Count == 0 && fxClipOffset == 0 && !clipsTruncated && unreadable.Count == 0;
                var syncUnreadableCount = unreadable.Count;
                var syncRows = ScanComponents(root, "ModularAvatarBlendshapeSync", shapeFilter, renderers, unreadable);
                var syncCoverageComplete = unreadable.Count == syncUnreadableCount;
                var isPlaying = EditorApplication.isPlaying;
                var poseRows = ReadPoseWeights(renderers, shapeFilter);
                var poseIdentity = new JObject
                {
                    ["avatarPath"] = avatarPath, ["scenePath"] = root.gameObject.scene.path,
                    ["rendererPaths"] = new JArray(rendererFilter.OrderBy(path => path, StringComparer.Ordinal)),
                    ["blendshapeNames"] = new JArray(shapeFilter.OrderBy(name => name, StringComparer.Ordinal)),
                };
                var defaultPose = isPlaying ? ReadDefaultPose(poseIdentity) : RecordDefaultPose(poseIdentity, poseRows);
                var result = new ScanResult
                {
                    avatarPath = avatarPath,
                    scenePath = root.gameObject.scene.path,
                    blendshapeNames = shapeFilter.OrderBy(value => value, StringComparer.Ordinal).ToArray(),
                    renderers = renderers.Select(item => new RendererResult
                    {
                        rendererPath = item.Path,
                        componentIndex = item.ComponentIndex,
                        meshName = item.Renderer.sharedMesh.name,
                        totalBlendshapeCount = item.Renderer.sharedMesh.blendShapeCount
                    }).ToArray(),
                    observationMode = isPlaying ? "play" : "edit",
                    defaultPose = defaultPose,
                    staticNonZero = (defaultPose["nonZero"] as JArray)?.Cast<object>().ToArray() ?? Array.Empty<object>(),
                    playPose = isPlaying ? new JObject
                    {
                        ["observed"] = true, ["nonZero"] = poseRows,
                        ["animationBindings"] = ObservePlayBindings(root, renderers, poseRows, unreadable),
                    } : new JObject { ["observed"] = false },
                    fxClipDrivers = clipDrivers,
                    unresolvedFxTargets = unresolved.OrderBy(item => item.rendererPath, StringComparer.Ordinal)
                        .ThenBy(item => item.blendshapeName, StringComparer.Ordinal)
                        .Select(item => new { item.rendererPath, item.blendshapeName }).ToArray(),
                    fxClipDriversTruncated = clipsTruncated,
                    fxClipOffset = fxClipOffset,
                    nextFxClipOffset = clipsTruncated ? (int?)(fxClipOffset + clipDrivers.Length) : null,
                    clipPaths = clipPaths.OrderBy(value => value, StringComparer.Ordinal).ToArray(),
                    maShapeChangers = ScanComponents(root, "ModularAvatarShapeChanger", shapeFilter, renderers, unreadable),
                    maBlendshapeSyncs = syncRows,
                    aaoMeshRemovers = ScanComponents(root, "RemoveMesh", shapeFilter, renderers, unreadable)
                };
                result.sameNamedShapeDriverCoverage = BuildSameNamedShapeDriverCoverage(renderers, clipDrivers, syncRows, shapeFilter,
                    fxCoverageComplete, syncCoverageComplete);
                result.unreadableDriverSources = unreadable.ToArray();
                // This receipt alone can only prove a whole scan from zero. The host joins paged receipts.
                result.driverScanComplete = fxClipOffset == 0 && !clipsTruncated && unreadable.Count == 0;
                var message = unreadable.Count > 0 ? "Some driver sources could not be read."
                    : clipsTruncated ? "Continue with nextFxClipOffset and the same filters."
                    : "Reached the end of the FX drivers. Full coverage requires all pages from offset zero.";
                return VRCForgeToolResult.Completed(message, result);
            }
            catch (Exception exception)
            {
                return VRCForgeToolResult.FailedWithException("Blendshape driver scan failed: " + exception.Message, exception);
            }
        }

        private sealed class SelectedRenderer { public SkinnedMeshRenderer Renderer; public string Path; public int ComponentIndex; }
        private sealed class ControllerSource { public RuntimeAnimatorController Controller; public string BindingBasePath; }

        private static SelectedRenderer SelectRenderer(SkinnedMeshRenderer renderer) => new SelectedRenderer
        {
            Renderer = renderer, Path = ComponentCrudCore.GetHierarchyPath(renderer.transform),
            ComponentIndex = Array.IndexOf(renderer.GetComponents<SkinnedMeshRenderer>(), renderer)
        };

        private static IEnumerable<string> ShapeNames(SelectedRenderer selected)
        {
            var mesh = selected.Renderer.sharedMesh;
            for (int i = 0; i < mesh.blendShapeCount; i++) yield return mesh.GetBlendShapeName(i);
        }

        private static bool Visible(SkinnedMeshRenderer renderer) =>
            renderer.enabled && renderer.gameObject.activeInHierarchy && !renderer.forceRenderingOff
                && renderer.shadowCastingMode != UnityEngine.Rendering.ShadowCastingMode.ShadowsOnly;

        internal static object InspectSameNamedShapeDriverCoverage(SkinnedMeshRenderer subject)
        {
            var avatar = subject.GetComponentInParent<Animator>(true);
            return avatar ? InspectSameNamedShapeDriverCoverage(avatar.transform, subject,
                avatar.GetComponentsInChildren<SkinnedMeshRenderer>().Where(Visible)) : null;
        }

        internal static object InspectSameNamedShapeDriverCoverage(Transform root, SkinnedMeshRenderer body,
            IEnumerable<SkinnedMeshRenderer> outerRenderers)
        {
            var selected = new[] { body }.Concat(outerRenderers)
                .Where(renderer => renderer != null && renderer.sharedMesh != null)
                .Distinct().Select(SelectRenderer).ToArray();
            var sharedNames = new HashSet<string>(ShapeNames(selected[0]), StringComparer.Ordinal);
            sharedNames.IntersectWith(selected.Skip(1).SelectMany(ShapeNames));
            if (sharedNames.Count == 0)
                return new { schema = "vrcforge.same_named_shape_driver_coverage.v1", complete = true,
                    evidenceScope = "Supplied renderers share no BlendShape names.", rendererPairCount = 0, pairs = Array.Empty<object>() };
            var unreadable = new List<object>();
            var unresolved = new HashSet<(string rendererPath, string blendshapeName)>();
            var rendererFilter = new HashSet<string>(selected.Select(item => item.Path), StringComparer.Ordinal);
            var fxDrivers = ScanClips(root, selected, rendererFilter, sharedNames, new HashSet<string>(StringComparer.Ordinal),
                0, unreadable, unresolved, out var truncated);
            var fxCoverageComplete = !truncated && unreadable.Count == 0;
            var syncUnreadableCount = unreadable.Count;
            var syncRows = ScanComponents(root, "ModularAvatarBlendshapeSync", sharedNames, selected, unreadable);
            return BuildSameNamedShapeDriverCoverage(selected, fxDrivers, syncRows, sharedNames, fxCoverageComplete,
                unreadable.Count == syncUnreadableCount, firstOnly: true);
        }

        private static object BuildSameNamedShapeDriverCoverage(SelectedRenderer[] renderers, object[] fxDrivers,
            object[] syncRows, HashSet<string> shapeFilter, bool fxComplete, bool syncComplete, bool firstOnly = false)
        {
            var fx = (fxDrivers ?? Array.Empty<object>()).Select(value => JObject.FromObject(value)).ToArray();
            var sync = (syncRows ?? Array.Empty<object>()).Select(value => JObject.FromObject(value)).ToArray();
            var rendererPathsUnique = renderers.Select(item => item.Path).Distinct(StringComparer.Ordinal).Count() == renderers.Length;
            var pairs = new List<object>();
            for (var left = 0; left < renderers.Length && (!firstOnly || left == 0); left++)
            for (var right = left + 1; right < renderers.Length; right++)
            {
                var first = renderers[left];
                var second = renderers[right];
                var commonNames = ShapeNames(first).Intersect(ShapeNames(second), StringComparer.Ordinal);
                foreach (var name in commonNames.Where(name => Matches(shapeFilter, name)).OrderBy(value => value, StringComparer.Ordinal))
                {
                    var firstSync = sync.Where(row => (string)row["sourceRendererPath"] == second.Path
                        && (string)row["targetRendererPath"] == first.Path
                        && ((string)row["sourceBlendshapeName"] == name || (string)row["targetBlendshapeName"] == name)).ToArray();
                    var secondSync = sync.Where(row => (string)row["sourceRendererPath"] == first.Path
                        && (string)row["targetRendererPath"] == second.Path
                        && ((string)row["sourceBlendshapeName"] == name || (string)row["targetBlendshapeName"] == name)).ToArray();
                    var firstFx = fx.Where(row => (string)row["rendererPath"] == first.Path && (string)row["blendshapeName"] == name).ToArray();
                    var secondFx = fx.Where(row => (string)row["rendererPath"] == second.Path && (string)row["blendshapeName"] == name).ToArray();
                    var firstHasEvidence = firstSync.Any(row => (bool?)row["unresolved"] != true
                            && (string)row["sourceBlendshapeName"] == name && (string)row["targetBlendshapeName"] == name
                            && (bool?)row["activeInHierarchy"] == true && (bool?)row["componentEnabled"] == true) || firstFx.Length > 0;
                    var secondHasEvidence = secondSync.Any(row => (bool?)row["unresolved"] != true
                            && (string)row["sourceBlendshapeName"] == name && (string)row["targetBlendshapeName"] == name
                            && (bool?)row["activeInHierarchy"] == true && (bool?)row["componentEnabled"] == true) || secondFx.Length > 0;
                    var firstEvidenceComplete = fxComplete && syncComplete && rendererPathsUnique
                        && !firstSync.Any(row => (bool?)row["unresolved"] == true);
                    var secondEvidenceComplete = fxComplete && syncComplete && rendererPathsUnique
                        && !secondSync.Any(row => (bool?)row["unresolved"] == true);
                    var firstActive = Visible(first.Renderer);
                    var secondActive = Visible(second.Renderer);
                    pairs.Add(new
                    {
                        firstRendererPath = first.Path,
                        firstRendererComponentIndex = first.ComponentIndex,
                        secondRendererPath = second.Path,
                        secondRendererComponentIndex = second.ComponentIndex,
                        blendshapeName = name,
                        sourceEvidenceComplete = fxComplete && syncComplete && rendererPathsUnique,
                        firstRendererActive = firstActive,
                        secondRendererActive = secondActive,
                        firstRenderer = new { maBlendshapeSync = firstSync, authoredFxBindings = firstFx,
                            sourceEvidenceComplete = firstEvidenceComplete,
                            driverEvidenceMissing = firstActive && firstEvidenceComplete && !firstHasEvidence },
                        secondRenderer = new { maBlendshapeSync = secondSync, authoredFxBindings = secondFx,
                            sourceEvidenceComplete = secondEvidenceComplete,
                            driverEvidenceMissing = secondActive && secondEvidenceComplete && !secondHasEvidence }
                    });
                }
            }
            return new { schema = "vrcforge.same_named_shape_driver_coverage.v1", complete = fxComplete && syncComplete && rendererPathsUnique,
                evidenceScope = "Modular Avatar BlendshapeSync declarations with active/enabled state and authored FX animation bindings; an FX binding is not proof of a currently playing state.",
                rendererPairCount = pairs.Count, pairs = pairs.ToArray() };
        }

        private static JArray ReadPoseWeights(IEnumerable<SelectedRenderer> renderers, HashSet<string> shapeFilter)
        {
            var rows = renderers.SelectMany(item => Enumerable.Range(0, item.Renderer.sharedMesh.blendShapeCount)
                .Select(index => new { item.Path, Index = index, Name = item.Renderer.sharedMesh.GetBlendShapeName(index),
                    Weight = item.Renderer.GetBlendShapeWeight(index) }))
                .Where(item => item.Weight != 0f && Matches(shapeFilter, item.Name))
                .Select(item => new { rendererPath = item.Path, blendshapeIndex = item.Index,
                    blendshapeName = item.Name, currentWeight = item.Weight });
            return JArray.FromObject(rows);
        }

        private static JObject RecordDefaultPose(JObject identity, JArray rows)
        {
            var snapshot = new JObject
            {
                ["identity"] = identity, ["observed"] = true, ["nonZero"] = rows,
                ["capturedAt"] = DateTimeOffset.UtcNow.ToString("o"),
            };
            SessionState.SetString(DefaultPoseKey, snapshot.ToString(Newtonsoft.Json.Formatting.None));
            return snapshot;
        }

        private static JObject ReadDefaultPose(JObject identity)
        {
            var prior = SessionState.GetString(DefaultPoseKey, "");
            if (!string.IsNullOrEmpty(prior))
            {
                var snapshot = JObject.Parse(prior);
                if (JToken.DeepEquals(snapshot["identity"], identity)) return snapshot;
            }
            return new JObject { ["observed"] = false, ["reason"] = "matching_edit_sample_unavailable" };
        }

        private static JArray ObservePlayBindings(Transform root, SelectedRenderer[] renderers, JArray pose, List<object> unreadable)
        {
            var targets = renderers.ToDictionary(item => item.Renderer, item => item.Path);
            var active = new HashSet<(string path, string shape)>(pose.Select(row =>
                ((string)row["rendererPath"], (string)row["blendshapeName"])));
            var result = new JArray();
            foreach (var animator in root.GetComponentsInChildren<Animator>(false))
            {
                if (!animator.isActiveAndEnabled || !animator.isInitialized) continue;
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

        private static object[] ScanClips(Transform root, IEnumerable<SelectedRenderer> selectedRenderers,
            HashSet<string> rendererFilter, HashSet<string> shapeFilter, HashSet<string> clipPaths, int offset,
            List<object> unreadable, HashSet<(string rendererPath, string blendshapeName)> unresolved, out bool truncated)
        {
            var renderers = selectedRenderers.ToLookup(item => item.Path, StringComparer.Ordinal);
            var controllers = new List<ControllerSource>();
            var hasAvatarDescriptor = false;
            foreach (var descriptor in ComponentsByName(root, "VRCAvatarDescriptor"))
            {
                hasAvatarDescriptor = true;
                var serialized = new SerializedObject(descriptor);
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
                        controllers.Add(new ControllerSource { Controller = controller, BindingBasePath = "" });
                }
            }
            if (!hasAvatarDescriptor)
                foreach (var animator in root.GetComponentsInChildren<Animator>(true))
                    if (animator.runtimeAnimatorController != null)
                        controllers.Add(new ControllerSource { Controller = animator.runtimeAnimatorController,
                            BindingBasePath = RelativePath(root, animator.transform) });
            foreach (var component in ComponentsByName(root, "ModularAvatarMergeAnimator"))
            {
                var serialized = new SerializedObject(component);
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
                var relativeRoot = relativeRootProperty?.stringValue ?? "";
                var bindingBasePath = mode == "Absolute"
                    ? "" : (string.IsNullOrEmpty(relativeRoot) ? RelativePath(root, component.transform)
                        : relativeRoot == "$$$AVATAR_ROOT$$$" ? "" : relativeRoot);
                controllers.Add(new ControllerSource { Controller = controller, BindingBasePath = bindingBasePath });
            }

            var output = new List<object>();
            var matched = 0;
            foreach (var source in controllers.GroupBy(item => item.Controller.GetInstanceID() + ":" + item.BindingBasePath, StringComparer.Ordinal)
                .Select(group => group.First()))
            {
                var layers = ControllerLayers(source.Controller);
                if (layers == null)
                {
                    Unreadable(unreadable, "FX", AssetDatabase.GetAssetPath(source.Controller), "controller layers");
                    continue;
                }
                foreach (var layer in layers)
                foreach (var state in States(layer.stateMachine))
                foreach (var clip in Clips(state.motion))
                {
                    var effectiveClip = EffectiveClip(source.Controller, clip);
                    if (effectiveClip == null) continue;
                    var clipPath = AssetDatabase.GetAssetPath(effectiveClip);
                    if (!Matches(clipPaths, clipPath)) continue;
                    foreach (var binding in AnimationUtility.GetCurveBindings(effectiveClip))
                    {
                        if (binding.type != typeof(SkinnedMeshRenderer) || !binding.propertyName.StartsWith("blendShape.", StringComparison.OrdinalIgnoreCase)) continue;
                        var rendererPath = JoinPath(root, CombineRelativePath(source.BindingBasePath, binding.path));
                        var name = binding.propertyName.Substring("blendShape.".Length);
                        if (!Matches(rendererFilter, rendererPath) || !Matches(shapeFilter, name)) continue;
                        if (!renderers[rendererPath].Any(item => item.Renderer.sharedMesh.GetBlendShapeIndex(name) >= 0))
                        {
                            unresolved.Add((rendererPath, name));
                            continue;
                        }
                        var curve = AnimationUtility.GetEditorCurve(effectiveClip, binding);
                        if (curve == null)
                        {
                            Unreadable(unreadable, "FX", clipPath, binding.path + ":" + binding.propertyName);
                            continue;
                        }
                        if (curve.length == 0) continue;
                        if (matched++ < offset) continue;
                        if (output.Count == FxClipPageSize) { truncated = true; return output.ToArray(); }
                        var values = SampleCurve(curve);
                        output.Add(new { layerName = layer.name, stateName = state.name, motionTimeParameter = TimeParameter(state),
                            clipPath, clipName = effectiveClip.name, rendererPath, blendshapeName = name,
                            minValue = values.Min(), maxValue = values.Max(), rangeBasis = "sampled_curve_at_key_times_and_16_subdivisions_per_segment" });
                    }
                }
            }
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

        private static IEnumerable<AnimatorControllerLayer> ControllerLayers(RuntimeAnimatorController controller)
        {
            if (controller is AnimatorController animatorController) return animatorController.layers;
            if (controller is AnimatorOverrideController overrides) return ControllerLayers(overrides.runtimeAnimatorController);
            return null;
        }

        private static IEnumerable<AnimatorState> States(AnimatorStateMachine machine)
        {
            if (machine == null) yield break;
            foreach (var child in machine.states) yield return child.state;
            foreach (var child in machine.stateMachines)
                foreach (var state in States(child.stateMachine)) yield return state;
        }

        private static IEnumerable<AnimationClip> Clips(Motion motion)
        {
            if (motion is AnimationClip clip) { yield return clip; yield break; }
            if (!(motion is BlendTree tree)) yield break;
            foreach (var child in tree.children)
                foreach (var nested in Clips(child.motion)) yield return nested;
        }

        private static string TimeParameter(AnimatorState state)
        {
            var property = state.GetType().GetProperty("timeParameter", BindingFlags.Instance | BindingFlags.Public);
            var active = state.GetType().GetProperty("timeParameterActive", BindingFlags.Instance | BindingFlags.Public);
            return active?.GetValue(state, null) is bool enabled && enabled ? property?.GetValue(state, null) as string : "";
        }

        private static object[] ScanComponents(Transform root, string typeNamePart, HashSet<string> shapeFilter,
            IEnumerable<SelectedRenderer> selectedRenderers, List<object> unreadable)
        {
            var validPaths = new HashSet<string>(selectedRenderers.Select(item => item.Path), StringComparer.Ordinal);
            var rows = new List<object>();
            foreach (var component in ComponentsByName(root, typeNamePart))
            {
                var serialized = new SerializedObject(component);
                var componentPath = ComponentCrudCore.GetHierarchyPath(component.transform);
                if (typeNamePart == "ModularAvatarShapeChanger")
                {
                    var shapes = serialized.FindProperty("m_shapes");
                    if (shapes?.isArray != true)
                    {
                        Unreadable(unreadable, typeNamePart, componentPath, "m_shapes");
                        continue;
                    }
                    for (var i = 0; i < shapes.arraySize; i++)
                    {
                        var shape = shapes.GetArrayElementAtIndex(i);
                        var shapeName = shape.FindPropertyRelative("ShapeName");
                        if (shapeName?.propertyType != SerializedPropertyType.String)
                        {
                            Unreadable(unreadable, typeNamePart, componentPath, "m_shapes.ShapeName");
                            continue;
                        }
                        var name = shapeName.stringValue;
                        if (!Matches(shapeFilter, name)) continue;
                        var change = ReadEnum(shape.FindPropertyRelative("ChangeType"));
                        if (change == null) Unreadable(unreadable, typeNamePart, componentPath, "m_shapes.ChangeType");
                        var objectReference = shape.FindPropertyRelative("Object");
                        if (objectReference == null)
                            Unreadable(unreadable, typeNamePart, componentPath, "m_shapes.Object");
                        var reference = objectReference?.FindPropertyRelative("referencePath")?.stringValue ?? "";
                        var targetObject = ResolveObject(root, objectReference);
                        var target = targetObject != null ? ComponentCrudCore.GetHierarchyPath(targetObject.transform) : JoinPath(root, reference);
                        var targetRenderer = targetObject != null ? targetObject.GetComponent<SkinnedMeshRenderer>() : null;
                        if (targetRenderer == null || targetRenderer.sharedMesh == null
                            || targetRenderer.sharedMesh.GetBlendShapeIndex(name) < 0)
                        {
                            rows.Add(new { componentPath, unresolved = true, reason = "target_renderer_or_blendshape_not_found",
                                requestedRendererPath = target, blendshapeName = name, changeAction = change ?? "unreadable", activeInHierarchy = component.gameObject.activeInHierarchy });
                            continue;
                        }
                        if (validPaths.Count > 0 && !validPaths.Contains(target)) continue;
                        if (change == "Delete")
                        {
                            // MA can build a permanent removal or a conditional hide. The declaration alone
                            // cannot establish which topology is present on the built avatar.
                            rows.Add(new { componentPath, activeInHierarchy = component.gameObject.activeInHierarchy,
                                rendererPath = target, blendshapeName = name, changeAction = change,
                                targetWeightReadStatus = "not_applicable", meshEffect = "declared_section_removal",
                                builtMeshEffectVerified = false });
                            continue;
                        }
                        var value = shape.FindPropertyRelative("Value");
                        float? weight = value?.propertyType == SerializedPropertyType.Float ? value.floatValue : (float?)null;
                        if (weight.HasValue && (float.IsNaN(weight.Value) || float.IsInfinity(weight.Value))) weight = null;
                        if (!weight.HasValue) Unreadable(unreadable, typeNamePart, componentPath, "m_shapes.Value");
                        rows.Add(new { componentPath, activeInHierarchy = component.gameObject.activeInHierarchy, rendererPath = target,
                            blendshapeName = name, changeAction = change ?? "unreadable", targetWeight = weight,
                            targetWeightReadStatus = weight.HasValue ? "observed" : "unreadable", disablesWhenGameObjectInactive = true });
                    }
                }
                else if (typeNamePart == "ModularAvatarBlendshapeSync")
                {
                    var bindings = serialized.FindProperty("Bindings");
                    if (bindings?.isArray != true)
                    {
                        Unreadable(unreadable, typeNamePart, componentPath, "Bindings");
                        continue;
                    }
                    for (var i = 0; i < bindings.arraySize; i++)
                    {
                        var binding = bindings.GetArrayElementAtIndex(i);
                        var local = binding.FindPropertyRelative("LocalBlendshape");
                        var remote = binding.FindPropertyRelative("Blendshape");
                        if (local?.propertyType != SerializedPropertyType.String || remote?.propertyType != SerializedPropertyType.String)
                        {
                            Unreadable(unreadable, typeNamePart, componentPath, "Bindings.Blendshape or Bindings.LocalBlendshape");
                            continue;
                        }
                        var sourceName = remote.stringValue;
                        var targetName = string.IsNullOrWhiteSpace(local.stringValue) ? sourceName : local.stringValue;
                        if (!Matches(shapeFilter, sourceName) && !Matches(shapeFilter, targetName)) continue;
                        var referenceMesh = binding.FindPropertyRelative("ReferenceMesh");
                        if (referenceMesh == null)
                            Unreadable(unreadable, typeNamePart, componentPath, "Bindings.ReferenceMesh");
                        var reference = referenceMesh?.FindPropertyRelative("referencePath")?.stringValue ?? "";
                        var sourceObject = ResolveObject(root, referenceMesh);
                        var sourcePath = sourceObject != null ? ComponentCrudCore.GetHierarchyPath(sourceObject.transform) : JoinPath(root, reference);
                        var sourceRenderer = sourceObject != null ? sourceObject.GetComponent<SkinnedMeshRenderer>() : null;
                        var targetRenderer = component.GetComponent<SkinnedMeshRenderer>();
                        if (!validPaths.Contains(componentPath) && !validPaths.Contains(sourcePath)) continue;
                        var remap = binding.FindPropertyRelative("RemapCurve");
                        var valid = binding.FindPropertyRelative("RemapCurveIsValid");
                        var remapKeys = remap?.animationCurveValue?.keys.Select(key => new { key.time, key.value }).ToArray();
                        var remapValid = valid == null ? (bool?)null : valid.boolValue;
                        if (targetRenderer == null || targetRenderer.sharedMesh == null || targetRenderer.sharedMesh.GetBlendShapeIndex(targetName) < 0
                            || sourceRenderer == null || sourceRenderer.sharedMesh == null || sourceRenderer.sharedMesh.GetBlendShapeIndex(sourceName) < 0)
                        {
                            rows.Add(new { componentPath, unresolved = true, reason = "sync_source_or_target_renderer_blendshape_not_found",
                                sourceRendererPath = sourcePath, targetRendererPath = componentPath,
                                sourceBlendshapeName = sourceName, targetBlendshapeName = targetName, remapValid, remapKeys,
                                activeInHierarchy = component.gameObject.activeInHierarchy });
                            continue;
                        }
                        rows.Add(new { componentPath, activeInHierarchy = component.gameObject.activeInHierarchy,
                            sourceRendererPath = sourcePath, targetRendererPath = componentPath,
                            sourceBlendshapeName = sourceName, targetBlendshapeName = targetName, remapValid, remapKeys,
                            componentEnabled = (component as Behaviour)?.enabled ?? false });
                    }
                }
                else
                {
                    var rendererPath = componentPath;
                    if (validPaths.Count > 0 && !validPaths.Contains(rendererPath)) continue;
                    var selectedShapes = new List<string>();
                    var keys = serialized.FindProperty("shapeKeysSet");
                    var keyIterator = keys?.Copy();
                    while (keyIterator != null && keyIterator.Next(true))
                    {
                        if (keyIterator.propertyType == SerializedPropertyType.String
                            && keyIterator.propertyPath.StartsWith("shapeKeysSet.", StringComparison.Ordinal)
                            && Matches(shapeFilter, keyIterator.stringValue)) selectedShapes.Add(keyIterator.stringValue);
                    }
                    var componentKind = component.GetType().Name;
                    if (componentKind == "RemoveMeshByBlendShape")
                    {
                        if (keys == null)
                            Unreadable(unreadable, componentKind, componentPath, "shapeKeysSet");
                        if (selectedShapes.Count == 0 && shapeFilter.Count > 0) continue;
                        var tolerance = serialized.FindProperty("tolerance");
                        var invert = serialized.FindProperty("invertSelection");
                        if (tolerance?.propertyType != SerializedPropertyType.Float || invert?.propertyType != SerializedPropertyType.Boolean)
                            Unreadable(unreadable, componentKind, componentPath, "tolerance or invertSelection");
                        rows.Add(new { componentPath, activeInHierarchy = component.gameObject.activeInHierarchy, rendererPath,
                            blendshapeNames = selectedShapes.Distinct().ToArray(),
                            tolerance = tolerance?.propertyType == SerializedPropertyType.Float ? tolerance.doubleValue : (double?)null,
                            invertSelection = invert?.propertyType == SerializedPropertyType.Boolean ? invert.boolValue : (bool?)null,
                            unresolved = selectedShapes.Count == 0, componentKind });
                    }
                    else
                    {
                        var boxes = serialized.FindProperty("boxes");
                        var removeInBox = serialized.FindProperty("removeInBox");
                        if (boxes?.isArray != true || removeInBox?.propertyType != SerializedPropertyType.Boolean)
                            Unreadable(unreadable, componentKind, componentPath, "boxes or removeInBox");
                        var boxRows = new List<object>();
                        for (var i = 0; boxes?.isArray == true && i < boxes.arraySize; i++)
                        {
                            var box = boxes.GetArrayElementAtIndex(i);
                            var centerProperty = box.FindPropertyRelative("center");
                            var sizeProperty = box.FindPropertyRelative("size");
                            var rotationProperty = box.FindPropertyRelative("rotation");
                            if (centerProperty?.propertyType != SerializedPropertyType.Vector3
                                || sizeProperty?.propertyType != SerializedPropertyType.Vector3
                                || rotationProperty?.propertyType != SerializedPropertyType.Quaternion)
                            {
                                Unreadable(unreadable, componentKind, componentPath, "boxes.center, boxes.size or boxes.rotation");
                                continue;
                            }
                            var center = centerProperty.vector3Value;
                            var size = sizeProperty.vector3Value;
                            var rotation = rotationProperty.quaternionValue;
                            boxRows.Add(new
                            {
                                center = new { center.x, center.y, center.z },
                                size = new { size.x, size.y, size.z },
                                rotation = new { rotation.x, rotation.y, rotation.z, rotation.w }
                            });
                        }
                        rows.Add(new { componentPath, activeInHierarchy = component.gameObject.activeInHierarchy, rendererPath,
                            removeInBox = removeInBox?.propertyType == SerializedPropertyType.Boolean ? removeInBox.boolValue : (bool?)null,
                            boxes = boxRows.ToArray(), componentKind });
                    }
                }
            }
            return rows.ToArray();
        }

        private static string ReadEnum(SerializedProperty property)
        {
            if (property?.propertyType != SerializedPropertyType.Enum) return null;
            var names = property.enumNames;
            var index = property.enumValueIndex;
            return names != null && index >= 0 && index < names.Length ? names[index] : null;
        }

        private static void Unreadable(List<object> entries, string source, string path, string field)
        {
            entries.Add(new { source, path, field, status = "unreadable" });
        }

        private static IEnumerable<Component> ComponentsByName(Transform root, string typeNamePart) => root.GetComponentsInChildren<Component>(true)
            .Where(component => component != null && (typeNamePart == "RemoveMesh"
                ? component.GetType().FullName == "Anatawa12.AvatarOptimizer.RemoveMeshByBlendShape"
                    || component.GetType().FullName == "Anatawa12.AvatarOptimizer.RemoveMeshInBox"
                : component.GetType().Name == typeNamePart));

        private static string JoinPath(Transform root, string relative) => string.IsNullOrEmpty(relative)
            ? ComponentCrudCore.GetHierarchyPath(root) : ComponentCrudCore.GetHierarchyPath(root) + "/" + relative.Replace("\\", "/").Trim('/');

        private static GameObject ResolveObject(Transform root, SerializedProperty reference)
        {
            if (reference == null) return null;
            var direct = reference.FindPropertyRelative("targetObject")?.objectReferenceValue as GameObject;
            if (direct != null && direct.transform.IsChildOf(root)) return direct;
            var path = reference.FindPropertyRelative("referencePath")?.stringValue ?? "";
            if (path == "$$$AVATAR_ROOT$$$") return root.gameObject;
            return string.IsNullOrEmpty(path) ? null : root.Find(path)?.gameObject;
        }

        private static string RelativePath(Transform root, Transform target)
        {
            if (target == root) return "";
            return target != null && target.IsChildOf(root) ? AnimationUtility.CalculateTransformPath(target, root) : "";
        }

        private static string CombineRelativePath(string basePath, string bindingPath)
        {
            var baseValue = (basePath ?? "").Replace("\\", "/").Trim('/');
            var bindingValue = (bindingPath ?? "").Replace("\\", "/").Trim('/');
            return string.IsNullOrEmpty(baseValue) ? bindingValue
                : string.IsNullOrEmpty(bindingValue) ? baseValue : baseValue + "/" + bindingValue;
        }

        private static bool Matches(HashSet<string> filter, string name) => filter.Count == 0 || filter.Contains(name);
    }
}
