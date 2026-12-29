using System;
using System.Collections.Generic;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    [VRCForgeCommand(
        toolId: "vrc_scan_blendshape_drivers",
        Access = VRCForgeCommandAccess.ReadOnly,
        Summary = "when-to-use: inspect exact prefab and edit weights, FX conditions, shared bindings and curves. Repeat the same query in Play Mode to compare the retained edit sample with live weights and mesh topology. when-NOT-to-use: do not change assets or infer a mapping from names. Negative example: use vrc_inspect_blendshape_impact for bone and vertex evidence.")]
    public static partial class BlendshapeDriverScanner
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
            public List<object> fxClipSources;
            public object evidenceScope;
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
                var unreadable = new List<object>();
                var selected = root.GetComponentsInChildren<SkinnedMeshRenderer>(true)
                    .Where(item => item != null)
                    .Select(SelectRenderer)
                    .Where(item => rendererFilter.Count == 0 || rendererFilter.Contains(item.Path)).ToArray();
                var renderers = selected.Where(item => item.Renderer.sharedMesh != null).ToArray();
                foreach (var path in rendererFilter.Except(selected.Select(item => item.Path), StringComparer.Ordinal))
                    Unreadable(unreadable, "renderer", path, "exact path not found");
                foreach (var item in selected.Where(item => item.Renderer.sharedMesh == null))
                    Unreadable(unreadable, "renderer", item.Path, "sharedMesh");
                foreach (var group in selected.GroupBy(item => item.Path).Where(group => group.Count() > 1))
                    Unreadable(unreadable, "renderer", group.Key, "ambiguous hierarchy path or component");
                foreach (var name in shapeFilter.Except(renderers.SelectMany(ShapeNames), StringComparer.Ordinal))
                    Unreadable(unreadable, "blendShape", avatarPath, name);
                var sources = new List<object>();
                var unresolved = new HashSet<(string rendererPath, string blendshapeName)>();
                var clipDrivers = ScanClips(root, renderers, rendererFilter, shapeFilter, clipPaths, fxClipOffset, unreadable, unresolved, out var clipsTruncated, sources);
                var fxCoverageComplete = clipPaths.Count == 0 && fxClipOffset == 0 && !clipsTruncated && unreadable.Count == 0;
                var syncUnreadableCount = unreadable.Count;
                var syncRows = ScanComponents(root, "ModularAvatarBlendshapeSync", shapeFilter, renderers, unreadable);
                var syncCoverageComplete = unreadable.Count == syncUnreadableCount;
                var isPlaying = EditorApplication.isPlaying;
                var poseRows = ReadPoseWeights(renderers, shapeFilter);
                foreach (var row in poseRows.Where(row => !(bool)row["observed"]))
                    Unreadable(unreadable, "weight", (string)row["rendererPath"], (string)row["blendshapeName"]);
                var poseIdentity = new JObject
                {
                    ["avatarPath"] = avatarPath, ["scenePath"] = root.gameObject.scene.path,
                    ["rendererPaths"] = new JArray(rendererFilter.OrderBy(path => path, StringComparer.Ordinal)),
                    ["blendshapeNames"] = new JArray(shapeFilter.OrderBy(name => name, StringComparer.Ordinal)),
                };
                var snapshot = ReadSample(renderers, shapeFilter, poseRows);
                if (isPlaying)
                {
                    snapshot["ndmfProcessing"] = ProcessingObservation(root);
                    snapshot["animationBindings"] = ObservePlayBindings(root, renderers, poseRows, unreadable);
                }
                var defaultPose = isPlaying ? ReadDefaultPose(poseIdentity)
                    : RecordDefaultPose(poseIdentity, snapshot, renderers, shapeFilter);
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
                    playPose = isPlaying ? snapshot : new JObject { ["observed"] = false, ["reason"] = "edit_mode" },
                    fxClipSources = sources,
                    evidenceScope = new
                    {
                        driverScan = "Requested scene drivers only. Prefab availability, retained edit sample and live observations are separate.",
                        animation = "Direct transition conditions and authored curves do not prove runtime activation.",
                        mesh = "Observed sharedMesh topology counts only. Build provenance, regional removal and cause are unverified.",
                        buildVerified = false
                    },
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
        private sealed class ControllerSource { public RuntimeAnimatorController Controller; public Component Owner; public string BindingBasePath; }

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
            // Pair summaries refer to the paged binding rows and need not duplicate all keyframes.
            foreach (var row in fx) row.Remove("curveKeys");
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

        private static object[] ScanComponents(Transform root, string typeNamePart, HashSet<string> shapeFilter,
            IEnumerable<SelectedRenderer> selectedRenderers, List<object> unreadable)
        {
            var validPaths = new HashSet<string>(selectedRenderers.Select(item => item.Path), StringComparer.Ordinal);
            var rows = new List<object>();
            foreach (var component in ComponentsByName(root, typeNamePart))
            {
                using var serialized = new SerializedObject(component);
                var componentPath = ComponentCrudCore.GetHierarchyPath(component.transform);
                var componentKey = EngramFacts.Key(component);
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
                            Unreadable(unreadable, typeNamePart, componentPath, target + ":" + name);
                            rows.Add(new { componentPath, componentKey, unresolved = true, reason = "target_renderer_or_blendshape_not_found",
                                requestedRendererPath = target, blendshapeName = name, changeAction = change ?? "unreadable", activeInHierarchy = component.gameObject.activeInHierarchy });
                            continue;
                        }
                        if (!validPaths.Contains(target)) continue;
                        if (change == "Delete")
                        {
                            // MA can build a permanent removal or a conditional hide. The declaration alone
                            // cannot establish which topology is present on the built avatar.
                            rows.Add(new { componentPath, componentKey, activeInHierarchy = component.gameObject.activeInHierarchy,
                                rendererPath = target, blendshapeName = name, changeAction = change,
                                targetWeightReadStatus = "not_applicable", meshEffect = "declared_section_removal",
                                builtMeshEffectVerified = false });
                            continue;
                        }
                        var value = shape.FindPropertyRelative("Value");
                        float? weight = value?.propertyType == SerializedPropertyType.Float ? value.floatValue : (float?)null;
                        if (weight.HasValue && (float.IsNaN(weight.Value) || float.IsInfinity(weight.Value))) weight = null;
                        if (!weight.HasValue) Unreadable(unreadable, typeNamePart, componentPath, "m_shapes.Value");
                        rows.Add(new { componentPath, componentKey, activeInHierarchy = component.gameObject.activeInHierarchy, rendererPath = target,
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
                            Unreadable(unreadable, typeNamePart, componentPath, sourcePath + ":" + sourceName + " -> " + targetName);
                            rows.Add(new { componentPath, componentKey, unresolved = true, reason = "sync_source_or_target_renderer_blendshape_not_found",
                                sourceRendererPath = sourcePath, targetRendererPath = componentPath,
                                sourceBlendshapeName = sourceName, targetBlendshapeName = targetName, remapValid, remapKeys,
                                activeInHierarchy = component.gameObject.activeInHierarchy });
                            continue;
                        }
                        rows.Add(new { componentPath, componentKey, activeInHierarchy = component.gameObject.activeInHierarchy,
                            sourceRendererPath = sourcePath, targetRendererPath = componentPath,
                            sourceBlendshapeName = sourceName, targetBlendshapeName = targetName, remapValid, remapKeys,
                            componentEnabled = (component as Behaviour)?.enabled ?? false });
                    }
                }
                else
                {
                    var rendererPath = componentPath;
                    if (!validPaths.Contains(rendererPath)) continue;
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
                        if (keys != null && selectedShapes.Count == 0)
                            Unreadable(unreadable, componentKind, componentPath, "no shape keys resolved");
                        var tolerance = serialized.FindProperty("tolerance");
                        var invert = serialized.FindProperty("invertSelection");
                        if (tolerance?.propertyType != SerializedPropertyType.Float || invert?.propertyType != SerializedPropertyType.Boolean)
                            Unreadable(unreadable, componentKind, componentPath, "tolerance or invertSelection");
                        rows.Add(new { componentPath, componentKey, activeInHierarchy = component.gameObject.activeInHierarchy, rendererPath,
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
                        rows.Add(new { componentPath, componentKey, activeInHierarchy = component.gameObject.activeInHierarchy, rendererPath,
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
