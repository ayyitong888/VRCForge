using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Reflection;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.Animations;
using UnityEngine;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    internal static class AvatarPrimitiveCrudCore
    {
        internal static string GetTransformPath(Transform transform)
        {
            var segments = new Stack<string>();
            var current = transform;
            while (current != null)
            {
                segments.Push(current.name);
                current = current.parent;
            }
            return string.Join("/", segments);
        }

        internal static string NormalizePath(string value)
        {
            return (value ?? string.Empty).Replace("\\", "/").Trim().Trim('/');
        }

        internal static string NormalizeAssetPath(string value)
        {
            return (value ?? string.Empty).Replace("\\", "/").Trim();
        }

        internal static string NormalizeAssetDir(string value, string avatarName, string category)
        {
            return GeneratedAssetPaths.ResolveDirectory(value, avatarName, category, categorizeExplicit: true);
        }

        internal static void EnsureAssetFolder(string assetPath)
        {
            var normalized = GeneratedAssetPaths.ValidateNewAssetPath(assetPath);
            var parts = normalized.Split('/');
            if (parts.Length == 0 || parts[0] != "Assets")
            {
                throw new InvalidOperationException($"Generated asset folder must be under Assets: {assetPath}");
            }

            var current = "Assets";
            for (var index = 1; index < parts.Length; index++)
            {
                var next = $"{current}/{parts[index]}";
                if (!AssetDatabase.IsValidFolder(next))
                {
                    AssetDatabase.CreateFolder(current, parts[index]);
                }
                current = next;
            }
        }

        internal static string Sanitize(string value, string fallback)
        {
            var cleaned = new string((value ?? string.Empty).Select(c => char.IsLetterOrDigit(c) || c == '_' ? c : '_').ToArray()).Trim('_');
            return string.IsNullOrWhiteSpace(cleaned) ? fallback : cleaned;
        }

        internal static Type FindType(string fullNameOrShortName)
        {
            var requested = (fullNameOrShortName ?? string.Empty).Trim();
            if (string.IsNullOrWhiteSpace(requested))
            {
                return null;
            }
            if (requested.Equals("GameObject", StringComparison.OrdinalIgnoreCase)
                || requested.Equals("UnityEngine.GameObject", StringComparison.OrdinalIgnoreCase))
            {
                return typeof(GameObject);
            }
            foreach (var assembly in AppDomain.CurrentDomain.GetAssemblies())
            {
                Type direct = null;
                try { direct = assembly.GetType(requested, false); } catch { direct = null; }
                if (direct != null)
                {
                    return direct;
                }
            }
            if (!requested.Contains("."))
            {
                var unityType = FindType("UnityEngine." + requested);
                if (unityType != null)
                {
                    return unityType;
                }
            }
            Type match = null;
            var count = 0;
            foreach (var assembly in AppDomain.CurrentDomain.GetAssemblies())
            {
                Type[] types;
                try { types = assembly.GetTypes(); }
                catch (ReflectionTypeLoadException ex) { types = ex.Types.Where(t => t != null).ToArray(); }
                catch { continue; }
                foreach (var type in types)
                {
                    if (type == null || !string.Equals(type.Name, requested, StringComparison.Ordinal))
                    {
                        continue;
                    }
                    match = type;
                    count++;
                }
            }
            if (count == 1)
            {
                return match;
            }
            if (count > 1)
            {
                throw new InvalidOperationException($"Type '{requested}' is ambiguous; use a fully-qualified name.");
            }
            return null;
        }

        internal static Vector3 ReadVector3(JToken token, Vector3 fallback)
        {
            if (token == null)
            {
                return fallback;
            }
            if (token.Type == JTokenType.Array)
            {
                var array = (JArray)token;
                return new Vector3(
                    array.Count > 0 ? array[0].Value<float>() : fallback.x,
                    array.Count > 1 ? array[1].Value<float>() : fallback.y,
                    array.Count > 2 ? array[2].Value<float>() : fallback.z);
            }
            var obj = token as JObject;
            if (obj != null)
            {
                return new Vector3(
                    obj["x"]?.Value<float>() ?? fallback.x,
                    obj["y"]?.Value<float>() ?? fallback.y,
                    obj["z"]?.Value<float>() ?? fallback.z);
            }
            throw new InvalidOperationException("Vector3 value must be an array [x,y,z] or object {x,y,z}.");
        }

        internal static AnimatorState FindState(AnimatorStateMachine machine, string stateName)
        {
            if (machine == null || string.IsNullOrWhiteSpace(stateName))
            {
                return null;
            }
            foreach (var child in machine.states)
            {
                if (child.state != null && string.Equals(child.state.name, stateName, StringComparison.Ordinal))
                {
                    return child.state;
                }
            }
            foreach (var child in machine.stateMachines)
            {
                var nested = FindState(child.stateMachine, stateName);
                if (nested != null)
                {
                    return nested;
                }
            }
            return null;
        }

        internal static AnimatorStateMachine FindStateMachineForState(AnimatorStateMachine machine, string stateName)
        {
            if (machine == null || string.IsNullOrWhiteSpace(stateName))
            {
                return null;
            }
            if (machine.states.Any(child => child.state != null && string.Equals(child.state.name, stateName, StringComparison.Ordinal)))
            {
                return machine;
            }
            foreach (var child in machine.stateMachines)
            {
                var nested = FindStateMachineForState(child.stateMachine, stateName);
                if (nested != null)
                {
                    return nested;
                }
            }
            return null;
        }

        internal static string AssetPath(UnityEngine.Object obj)
        {
            return obj == null ? "" : AssetDatabase.GetAssetPath(obj);
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_write_animation_curve",
        PreviewMode = VRCForgePreviewMode.Explicit,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Edit one AnimationClip binding, one clip curves batch, or bounded existing clips batch. When to use: exact curve authoring or lossless binding migration. When NOT to use: workflow planning or silent destination overwrite. Supports preview."
    )]
    public static class WriteAnimationCurveTool
    {
        // The approved call owns this bounded backup and Undo group. No handle
        // survives a using scope, and only paths captured before mutation may
        // be restored or removed by compensation.
        internal sealed class AssetEditRecovery
        {
            private readonly Dictionary<string, byte[]> files = new Dictionary<string, byte[]>(StringComparer.Ordinal);
            private readonly Dictionary<string, string> metaDigests = new Dictionary<string, string>(StringComparer.Ordinal);
            private readonly Dictionary<string, Dictionary<long, string>> dirtyObjects = new Dictionary<string, Dictionary<long, string>>(StringComparer.Ordinal);
            private readonly List<string> newFolders = new List<string>();
            private int undoGroup = -1;

            internal void Capture(string path, JObject expectedClip = null)
            {
                if (files.ContainsKey(path)) return;
                if (string.IsNullOrWhiteSpace(path) || !path.StartsWith("Assets/", StringComparison.Ordinal))
                    throw new InvalidOperationException("Edit requires a persistent Assets path.");
                var absolute = SceneObjectCopyCore.ToAbsoluteAssetPath(path);
                if (File.Exists(absolute))
                {
                    if (expectedClip?["exists"]?.Value<bool?>() == false)
                        throw new InvalidOperationException(SceneObjectCopyCore.SceneChangedAfterPreview);
                    var evidence = SceneObjectCopyCore.ReadStableAssetEvidence(path, "authoring pre-state",
                        maxFileBytes: 64 * 1024 * 1024, captureFileBytes: bytes => files.Add(path, bytes));
                    var dirty = new Dictionary<long, string>();
                    foreach (var asset in AssetDatabase.LoadAllAssetsAtPath(path))
                        if (asset != null && EditorUtility.IsDirty(asset) && AssetDatabase.TryGetGUIDAndLocalFileIdentifier(asset, out string _, out long id))
                            dirty.Add(id, EditorJsonUtility.ToJson(asset));
                    if (dirty.Count > 0) dirtyObjects.Add(path, dirty);
                    metaDigests.Add(path, evidence.Meta.Digest);
                }
                else
                {
                    if (expectedClip?["exists"]?.Value<bool?>() == true)
                        throw new InvalidOperationException(SceneObjectCopyCore.SceneChangedAfterPreview);
                    GeneratedAssetPaths.ValidateNewAssetPath(path);
                    if (File.Exists(absolute + ".meta") || AssetDatabase.LoadMainAssetAtPath(path) != null)
                        throw new InvalidOperationException("New asset path or metadata is occupied.");
                    files.Add(path, null);
                    var folder = Path.GetDirectoryName(path)?.Replace("\\", "/");
                    while (!string.IsNullOrEmpty(folder) && folder != "Assets" && !AssetDatabase.IsValidFolder(folder))
                    {
                        if (!newFolders.Contains(folder)) newFolders.Add(folder);
                        folder = Path.GetDirectoryName(folder)?.Replace("\\", "/");
                    }
                }
            }

            internal void Begin()
            {
                Undo.IncrementCurrentGroup();
                undoGroup = Undo.GetCurrentGroup();
                Undo.SetCurrentGroupName("VRCForge: Curve and Animator Authoring");
            }

            internal void Complete() { Undo.CollapseUndoOperations(undoGroup); }

            internal bool Restore()
            {
                var restored = true;
                try { if (undoGroup >= 0) Undo.RevertAllDownToGroup(undoGroup); }
                catch { restored = false; }
                foreach (var entry in files.Reverse())
                {
                    try
                    {
                        var absolute = SceneObjectCopyCore.ToAbsoluteAssetPath(entry.Key);
                        if (entry.Value == null)
                        {
                            if (File.Exists(absolute) || File.Exists(absolute + ".meta"))
                            {
                                if (!AssetDatabase.DeleteAsset(entry.Key)) restored = false;
                            }
                            restored &= !File.Exists(absolute) && !File.Exists(absolute + ".meta");
                            continue;
                        }
                        var temp = absolute + ".vrcforge-restore-" + Guid.NewGuid().ToString("N");
                        try
                        {
                            using (var stream = new FileStream(temp, FileMode.CreateNew, FileAccess.Write, FileShare.None))
                                stream.Write(entry.Value, 0, entry.Value.Length);
                            File.Replace(temp, absolute, null);
                        }
                        finally { if (File.Exists(temp)) File.Delete(temp); }
                        AssetDatabase.ImportAsset(entry.Key, ImportAssetOptions.ForceSynchronousImport | ImportAssetOptions.ForceUpdate);
                        if (dirtyObjects.TryGetValue(entry.Key, out var dirty))
                        {
                            var reapplied = 0;
                            foreach (var asset in AssetDatabase.LoadAllAssetsAtPath(entry.Key))
                            {
                                if (asset == null || !AssetDatabase.TryGetGUIDAndLocalFileIdentifier(asset, out string _, out long id)
                                    || !dirty.TryGetValue(id, out var json)) continue;
                                EditorJsonUtility.FromJsonOverwrite(json, asset);
                                EditorUtility.SetDirty(asset);
                                var observed = JObject.Parse(EditorJsonUtility.ToJson(asset));
                                var original = JObject.Parse(json);
                                if (asset is AnimationClip)
                                {
                                    // Unity rebuilds this derived binding table when the clip is imported.
                                    (observed["AnimationClip"] as JObject)?.Remove("m_ClipBindingConstant");
                                    (original["AnimationClip"] as JObject)?.Remove("m_ClipBindingConstant");
                                }
                                if (JToken.DeepEquals(observed, original) && EditorUtility.IsDirty(asset)) reapplied++;
                            }
                            restored &= reapplied == dirty.Count;
                        }
                        var evidence = SceneObjectCopyCore.ReadStableAssetEvidence(entry.Key, "authoring compensation");
                        restored &= File.ReadAllBytes(absolute).SequenceEqual(entry.Value)
                            && evidence.Meta.Digest == metaDigests[entry.Key];
                    }
                    catch { restored = false; }
                }
                foreach (var folder in newFolders.OrderByDescending(item => item.Length))
                {
                    try
                    {
                        var absolute = SceneObjectCopyCore.ToAbsoluteAssetPath(folder);
                        if (Directory.Exists(absolute))
                        {
                            if (Directory.EnumerateFileSystemEntries(absolute).Any()) restored = false;
                            else restored &= AssetDatabase.DeleteAsset(folder);
                        }
                    }
                    catch { restored = false; }
                }
                return restored;
            }
        }

        internal static VRCForgeToolResult EditFailure(string code, Exception exception, bool mutationStarted,
            string phase, AssetEditRecovery recovery)
        {
            if (!mutationStarted && exception.Message == SceneObjectCopyCore.SceneChangedAfterPreview)
                return VRCForgeToolResult.TargetChanged(exception.Message);
            if (!mutationStarted)
                return VRCForgeToolResult.RejectedBeforeMutation(code, exception.Message, "unity_core_tool", phase,
                    exception: exception);
            var restored = recovery != null && recovery.Restore();
            return VRCForgeToolResult.FailedWithException(code, exception.Message, exception, new
            {
                schema = "vrcforge.authoring_failure.v1", ok = false, failureLayer = "unity_core_tool",
                failurePhase = phase, mutationStarted = true, committed = false,
                commitState = restored ? "rolled_back" : "unknown", commitStateKnown = restored,
                restored, checkpointRecoveryRequired = !restored, temporaryCleanupRequired = !restored, retryable = false
            });
        }

        internal static JObject ObserveClipFile(JObject arguments, string path, AnimationClip clip, bool preview,
            JObject clipRequest = null)
        {
            var targets = arguments["previewClips"] as JArray;
            if (!preview && targets == null) return null;
            var current = new JObject { ["clipPath"] = path, ["exists"] = clip != null };
            if (clip != null)
            {
                current["assetGuid"] = AssetDatabase.AssetPathToGUID(path);
                var curves = new JArray();
                var row = clipRequest ?? arguments;
                foreach (var field in row["curves"] as JArray ?? new JArray(row.DeepClone()))
                {
                    var type = AvatarPrimitiveCrudCore.FindType((string)field["componentType"] ?? "GameObject");
                    var binding = new EditorCurveBinding { type = type,
                        path = ComponentCrudCore.NormalizePath((string)(field["bindingPath"] ?? field["objectPath"]) ?? ""),
                        propertyName = ((string)field["propertyName"] ?? "").Trim() };
                    curves.Add(JToken.FromObject(new { curve = DescribeCurve(AnimationUtility.GetEditorCurve(clip, binding)) })["curve"]);
                    if (arguments.Value<string>("action") == "retarget_curve")
                    {
                        binding.path = ComponentCrudCore.NormalizePath((string)field["sourceBindingPath"] ?? binding.path);
                        binding.type = AvatarPrimitiveCrudCore.FindType((string)field["sourceComponentType"] ?? type.FullName);
                        binding.propertyName = ((string)field["sourcePropertyName"] ?? "").Trim();
                        curves.Add(JToken.FromObject(new { curve = DescribeCurve(AnimationUtility.GetEditorCurve(clip, binding)) })["curve"]);
                    }
                }
                current["previewCurves"] = curves;
            }
            else if (SceneObjectCopyCore.AssetOrMetaExists(path))
                throw new InvalidOperationException(preview ? "The clip destination or metadata is occupied." : SceneObjectCopyCore.SceneChangedAfterPreview);
            if (!preview)
            {
                var target = targets.OfType<JObject>().SingleOrDefault(item => (string)item["clipPath"] == path);
                if (target == null || target.Value<bool>("exists") != (clip != null)
                    || (string)target["assetGuid"] != (string)current["assetGuid"]
                    || (target["previewCurves"] != null && !JToken.DeepEquals(target["previewCurves"], current["previewCurves"])))
                    throw new InvalidOperationException(SceneObjectCopyCore.SceneChangedAfterPreview);
            }
            return current;
        }

        public class Parameters
        {
            [VRCForgeInput("Curve action: set_curve, delete_curve, or retarget_curve.", IsRequired = false)] public string action { get; set; } = "set_curve";
            [VRCForgeInput("AnimationClip asset path; required unless clips is provided.", IsRequired = false)] public string clipPath { get; set; } = "";
            [VRCForgeInput("Scene Animator root hierarchy path, required for scene/avatar edits. bindingPath is relative to this root; do not include the root name. Mutually exclusive with assetOnly=true.", IsRequired = false)] public string animatorRootPath { get; set; } = "";
            [VRCForgeInput("Use true only for explicitly asset-only reusable clip authoring without a scene target. This does not verify any scene object or animation effect. Otherwise supply animatorRootPath.", IsRequired = false)] public bool? assetOnly { get; set; } = false;
            [VRCForgeInput("Return the curve change plan without writing.", IsRequired = false)] public bool? preview { get; set; } = false;
            [VRCForgeInput("Optional relative binding path.", IsRequired = false)] public string bindingPath { get; set; } = "";
            [VRCForgeInput("Optional compatibility alias for bindingPath.", IsRequired = false)] public string objectPath { get; set; } = "";
            [VRCForgeInput("Binding component type.", IsRequired = false)] public string componentType { get; set; } = "GameObject";
            [VRCForgeInput("Serialized animation property name; required when curves is absent.", IsRequired = false)] public string propertyName { get; set; } = "";
            [VRCForgeInput("Retarget source binding path; defaults to bindingPath.", IsRequired = false)] public string sourceBindingPath { get; set; } = "";
            [VRCForgeInput("Retarget source component type; defaults to componentType.", IsRequired = false)] public string sourceComponentType { get; set; } = "";
            [VRCForgeInput("Retarget source serialized property name.", IsRequired = false)] public string sourcePropertyName { get; set; } = "";
            [VRCForgeInput("Delete the source binding after retargeting; false copies it.", IsRequired = false)] public bool? deleteSource { get; set; } = true;
            [VRCForgeInput("Allow replacing an existing destination binding. Defaults false.", IsRequired = false)] public bool? overwriteExisting { get; set; } = false;
            [VRCForgeInput("Optional animation keyframe array.", IsRequired = false)] public object[] keys { get; set; }
            [VRCForgeInput("Optional batch of up to 256 curves on this clip; mutually exclusive with single-curve fields. Supports at most 4096 keys and 512 KiB.", IsRequired = false)] public object[] curves { get; set; }
            [VRCForgeInput("Optional atomic batch of 1..32 existing clips, each clipPath and curves; total 4096 keys/512 KiB. Mutually exclusive with single clip fields.", IsRequired = false)] public object[] clips { get; set; }
            [VRCForgeInput("Target clip identities and curve values observed in the preview.", IsRequired = false)] public object[] previewClips { get; set; }
            [VRCForgeInput("Optional constant curve value.", IsRequired = false)] public float? constantFloat { get; set; }
        }

        public static object HandleCommand(JObject @params)
        {
            if (@params?.Property("clips") != null) return UnityAnimationCurveBatch.HandleClips(@params);
            if (@params?.Property("curves") != null) return UnityAnimationCurveBatch.HandleCommand(@params);
            var recovery = new AssetEditRecovery();
            var mutationStarted = false;
            var failurePhase = "pre_mutation_validation";
            try
            {
                @params = @params ?? new JObject();
                var action = NormalizeAction(@params["action"]?.ToString() ?? "set_curve");
                var clipPath = AvatarPrimitiveCrudCore.NormalizeAssetPath(@params["clipPath"]?.ToString() ?? "");
                var preview = @params["preview"]?.Value<bool?>() ?? false;
                if (string.IsNullOrWhiteSpace(clipPath))
                {
                    return VRCForgeToolResult.Failed("clipPath is required.");
                }
                var bindingPath = ComponentCrudCore.NormalizePath(@params["bindingPath"]?.ToString() ?? @params["objectPath"]?.ToString() ?? "");
                var componentTypeText = @params["componentType"]?.ToString() ?? "GameObject";
                var propertyName = (@params["propertyName"]?.ToString() ?? "").Trim();
                if (string.IsNullOrWhiteSpace(propertyName))
                {
                    return VRCForgeToolResult.Failed("propertyName is required.");
                }
                var type = AvatarPrimitiveCrudCore.FindType(componentTypeText)
                    ?? throw new InvalidOperationException($"Binding component type not found: {componentTypeText}");
                var binding = new EditorCurveBinding { path = bindingPath, type = type, propertyName = propertyName };
                var bindingRoot = ResolveBindingRoot(@params);
                if (action != "delete_curve" && bindingRoot != null) ValidateBindingTarget(bindingRoot, binding);
                var existingClip = AssetDatabase.LoadAssetAtPath<AnimationClip>(clipPath);
                var clipFile = ObserveClipFile(@params, clipPath, existingClip, preview);
                if (existingClip == null && action == "set_curve")
                {
                    clipPath = GeneratedAssetPaths.ValidateNewAssetPath(clipPath);
                    if (AssetDatabase.LoadMainAssetAtPath(clipPath) != null
                        || File.Exists(SceneObjectCopyCore.ToAbsoluteAssetPath(clipPath)))
                        throw new InvalidOperationException("The clip path is occupied by a non-AnimationClip asset.");
                }
                EditorCurveBinding? sourceBinding = null;
                var deleteSource = @params["deleteSource"]?.Value<bool?>() ?? true;
                var overwriteExisting = @params["overwriteExisting"]?.Value<bool?>() ?? false;
                // Build and validate every requested key before creating a clip or folder.
                var requestedCurve = action == "set_curve" ? BuildCurve(@params) : null;
                var originalDestination = existingClip != null ? AnimationUtility.GetEditorCurve(existingClip, binding) : null;
                if (action == "set_curve" && originalDestination != null && !overwriteExisting)
                    throw new InvalidOperationException("Destination already has a curve and overwriteExisting is false.");
                if (action != "set_curve" && existingClip == null)
                    throw new InvalidOperationException($"AnimationClip not found for action '{action}': {clipPath}");
                object plan;
                if (action == "retarget_curve")
                {
                    var sourceBindingPathText = @params["sourceBindingPath"]?.ToString();
                    if (sourceBindingPathText == null) sourceBindingPathText = bindingPath;
                    var sourceBindingPath = ComponentCrudCore.NormalizePath(sourceBindingPathText);
                    var sourceComponentTypeText = @params["sourceComponentType"]?.ToString();
                    if (string.IsNullOrWhiteSpace(sourceComponentTypeText)) sourceComponentTypeText = componentTypeText;
                    var sourceType = AvatarPrimitiveCrudCore.FindType(sourceComponentTypeText)
                        ?? throw new InvalidOperationException($"Source binding component type not found: {sourceComponentTypeText}");
                    var sourcePropertyName = (@params["sourcePropertyName"]?.ToString() ?? "").Trim();
                    if (string.IsNullOrWhiteSpace(sourcePropertyName))
                    {
                        return VRCForgeToolResult.Failed("sourcePropertyName is required for retarget_curve.");
                    }
                    sourceBinding = new EditorCurveBinding
                    {
                        path = sourceBindingPath,
                        type = sourceType,
                        propertyName = sourcePropertyName
                    };
                    var sourceCurve = existingClip == null
                        ? null
                        : AnimationUtility.GetEditorCurve(existingClip, sourceBinding.Value);
                    var destinationCurve = existingClip == null
                        ? null
                        : AnimationUtility.GetEditorCurve(existingClip, binding);
                    if (BindingsEqual(sourceBinding.Value, binding))
                        throw new InvalidOperationException("Retarget source and destination bindings are identical.");
                    if (sourceCurve == null) throw new InvalidOperationException("Retarget source curve was not found.");
                    if (destinationCurve != null && !overwriteExisting)
                        throw new InvalidOperationException("Retarget destination already has a curve and overwriteExisting is false.");
                    requestedCurve = new AnimationCurve(sourceCurve.keys)
                    { preWrapMode = sourceCurve.preWrapMode, postWrapMode = sourceCurve.postWrapMode };
                    plan = new
                    {
                        action,
                        clipPath,
                        sourceBindingPath,
                        sourceComponentType = sourceType.FullName,
                        sourcePropertyName,
                        bindingPath,
                        componentType = type.FullName,
                        propertyName,
                        sourceExists = sourceCurve != null,
                        destinationExists = destinationCurve != null,
                        deleteSource,
                        overwriteExisting,
                        willCreateClip = false
                    };
                }
                else
                {
                    plan = new
                    {
                        action,
                        clipPath,
                        bindingPath,
                        componentType = type.FullName,
                        propertyName,
                        willCreateClip = existingClip == null && action == "set_curve",
                        keyCount = (@params["keys"] as JArray)?.Count ?? 0,
                        constantFloat = @params["constantFloat"]?.Value<float?>()
                    };
                }
                if (preview)
                {
                    return VRCForgeToolResult.Completed($"Preview: would {action} on AnimationClip '{clipPath}'.", new { ok = true, preview = true,
                        isPlayMode = EditorApplication.isPlaying, checkpointBlockedByPlayMode = CheckpointPrepareTool.BlockedByPlayMode,
                        plan, clipFiles = new JArray(clipFile),
                        bindingTargetValidated = action != "delete_curve" && bindingRoot != null });
                }

                recovery.Capture(clipPath, clipFile);
                recovery.Begin();
                mutationStarted = true;
                failurePhase = "unity_mutation";
                var clip = LoadOrCreateClip(clipPath, action == "set_curve");
                if (clip == null)
                {
                    throw new InvalidOperationException($"AnimationClip not found for action '{action}': {clipPath}");
                }
                if (action == "retarget_curve")
                {
                    var source = sourceBinding.Value;
                    if (BindingsEqual(source, binding))
                    {
                        throw new InvalidOperationException("Retarget source and destination bindings are identical.");
                    }
                    var sourceCurve = AnimationUtility.GetEditorCurve(clip, source);
                    if (sourceCurve == null)
                    {
                        throw new InvalidOperationException(
                            $"Retarget source curve was not found: path='{source.path}', type='{source.type.FullName}', property='{source.propertyName}'.");
                    }
                    var destinationCurve = AnimationUtility.GetEditorCurve(clip, binding);
                    if (destinationCurve != null && !overwriteExisting)
                    {
                        throw new InvalidOperationException(
                            $"Retarget destination already has a curve and overwriteExisting is false: path='{binding.path}', type='{binding.type.FullName}', property='{binding.propertyName}'.");
                    }
                    var copiedCurve = new AnimationCurve(sourceCurve.keys)
                    {
                        preWrapMode = sourceCurve.preWrapMode,
                        postWrapMode = sourceCurve.postWrapMode
                    };
                    Undo.RegisterCompleteObjectUndo(clip, "Retarget animation curve binding");
                    AnimationUtility.SetEditorCurve(clip, binding, copiedCurve);
                    if (deleteSource)
                    {
                        AnimationUtility.SetEditorCurve(clip, source, null);
                    }
                }
                else
                {
                    Undo.RegisterCompleteObjectUndo(clip, "Write animation curve");
                    if (action == "delete_curve")
                    {
                        AnimationUtility.SetEditorCurve(clip, binding, null);
                    }
                    else
                    {
                        AnimationUtility.SetEditorCurve(clip, binding, requestedCurve);
                    }
                }
                EditorUtility.SetDirty(clip);
                failurePhase = "asset_save";
                AssetDatabase.SaveAssetIfDirty(clip);
                if (EditorUtility.IsDirty(clip)) throw new InvalidOperationException("AnimationClip remained dirty after save.");
                failurePhase = "persisted_readback";
                AssetDatabase.ImportAsset(clipPath, ImportAssetOptions.ForceSynchronousImport | ImportAssetOptions.ForceUpdate);
                var readbackClip = AssetDatabase.LoadAssetAtPath<AnimationClip>(clipPath)
                    ?? throw new InvalidOperationException("AnimationClip persisted readback failed.");
                var actualCurve = AnimationUtility.GetEditorCurve(readbackClip, binding);
                if (!CurvesEqual(action == "delete_curve" ? null : requestedCurve, actualCurve))
                    throw new InvalidOperationException("Animation curve persisted keys, weights or wrap modes differ from the request.");
                if (sourceBinding.HasValue && !CurvesEqual(deleteSource ? null : requestedCurve,
                    AnimationUtility.GetEditorCurve(readbackClip, sourceBinding.Value)))
                    throw new InvalidOperationException("Retarget source persisted readback differs from the request.");
                var evidence = SceneObjectCopyCore.ReadStableAssetEvidence(clipPath, "animation curve readback");
                recovery.Complete();
                return VRCForgeToolResult.Completed($"Animation curve action '{action}' completed.", new
                {
                    schema = "vrcforge.animation_curve_write.v1", verified = true, persistedReadback = true,
                    mutationStarted = true, mutationApplied = true, committed = true, commitState = "committed",
                    checkpointRecoveryRequired = false, temporaryCleanupRequired = false,
                    readback = new { persisted = true, clipPath, assetGuid = evidence.Guid, fileDigest = evidence.File.Digest,
                        keyCount = actualCurve?.length ?? 0, curve = DescribeCurve(actualCurve) },
                    ok = true,
                    preview = false,
                    bindingTargetValidated = action != "delete_curve" && bindingRoot != null,
                    action,
                    clipPath = AssetDatabase.GetAssetPath(readbackClip),
                    bindingPath,
                    componentType = type.FullName,
                    propertyName,
                    sourceBindingPath = sourceBinding?.path,
                    sourceComponentType = sourceBinding?.type?.FullName,
                    sourcePropertyName = sourceBinding?.propertyName,
                    deleteSource = action == "retarget_curve" ? (bool?)deleteSource : null,
                    overwriteExisting
                });
            }
            catch (Exception ex)
            {
                return EditFailure("animation_curve_write_failed", ex, mutationStarted, failurePhase, recovery);
            }
        }

        internal static AnimationCurve BuildCurveForBatch(JObject arguments) => BuildCurve(arguments);
        internal static object DescribeCurveForBatch(AnimationCurve curve) => DescribeCurve(curve);
        internal static AnimationClip LoadOrCreateClipForBatch(string path) => LoadOrCreateClip(path, true);

        internal static GameObject ResolveBindingRoot(JObject arguments)
        {
            var path = arguments["animatorRootPath"]?.ToString() ?? "";
            var assetOnly = arguments["assetOnly"]?.Value<bool?>() ?? false;
            if (assetOnly && !string.IsNullOrWhiteSpace(path))
                throw new InvalidOperationException("assetOnly=true cannot be combined with animatorRootPath. Choose scene binding validation or explicit asset-only authoring.");
            if (assetOnly) return null;
            if (string.IsNullOrWhiteSpace(path))
                throw new InvalidOperationException("animatorRootPath is required for scene/avatar animation edits. Read the actual Animator root hierarchy path, pass it as animatorRootPath, and use bindingPath relative to it (empty for the root itself). For intentionally reusable clip asset authoring without a scene target, explicitly pass assetOnly=true; this does not verify a scene effect.");
            return ComponentCrudCore.ResolveGameObject(path);
        }

        internal static void ValidateBindingTarget(GameObject root, EditorCurveBinding binding)
        {
            if (root == null) throw new InvalidOperationException("Animation binding root does not exist.");
            var target = string.IsNullOrEmpty(binding.path) ? root.transform : root.transform.Find(binding.path);
            var context = $"bindingPath='{binding.path}', componentType='{binding.type?.FullName}', propertyName='{binding.propertyName}', animatorRoot='{ComponentCrudCore.GetHierarchyPath(root.transform)}'";
            var guidance = $" Binding paths are relative to this Animator root; use an empty path for the root itself. Inspect its hierarchy and read the component's animatable properties before retrying; do not repeat the same binding unchanged.";
            if (target == null)
            {
                var prefix = root.name + "/";
                var hint = binding.path.StartsWith(prefix, StringComparison.Ordinal)
                    && root.transform.Find(binding.path.Substring(prefix.Length)) != null
                    ? $" The root name appears twice; the existing relative object path is '{binding.path.Substring(prefix.Length)}'." : "";
                throw new InvalidOperationException($"Animation binding object does not exist: {context}.{hint}{guidance}");
            }
            if (AnimationUtility.GetAnimatedObject(root, binding) == null)
                throw new InvalidOperationException($"Animation binding component does not exist on the object: {context}.{guidance}");
            if (AnimationUtility.GetEditorCurveValueType(root, binding) == null)
                throw new InvalidOperationException($"Animation binding property does not exist or cannot be animated: {context}.{guidance}");
        }

        private const string TimingPath = "__VRCForgeWriteDefaultsTiming";
        private const string TimingProperty = "VRCForgeWriteDefaultsTiming";

        internal static void AddTimingCurve(AnimationClip clip)
        {
            // A reserved, nonexistent binding keeps a generated placeholder non-empty without animating the avatar.
            var binding = EditorCurveBinding.FloatCurve(TimingPath, typeof(GameObject), TimingProperty);
            AnimationUtility.SetEditorCurve(clip, binding, AnimationCurve.Constant(0f, 1f / 60f, 0f));
        }

        internal static bool IsTimingCurve(EditorCurveBinding binding) => !binding.isPPtrCurve
            && binding.type == typeof(GameObject) && binding.path == TimingPath && binding.propertyName == TimingProperty;

        internal static void ValidateClipBindings(GameObject root, AnimationClip clip)
        {
            if (clip == null) return;
            foreach (var binding in AnimationUtility.GetCurveBindings(clip).Concat(AnimationUtility.GetObjectReferenceCurveBindings(clip)))
                if (!IsTimingCurve(binding)) ValidateBindingTarget(root, binding);
        }

        private static string NormalizeAction(string value)
        {
            var action = (value ?? "").Trim().ToLowerInvariant().Replace("-", "_");
            if (action == "delete" || action == "remove")
            {
                return "delete_curve";
            }
            if (action == "retarget" || action == "move_binding" || action == "copy_curve")
            {
                return "retarget_curve";
            }
            if (action == "set" || action == "create" || action == "replace")
            {
                return "set_curve";
            }
            if (action == "set_curve" || action == "delete_curve" || action == "retarget_curve")
            {
                return action;
            }
            throw new InvalidOperationException($"Unsupported animation curve action: {value}");
        }

        private static bool BindingsEqual(EditorCurveBinding left, EditorCurveBinding right)
        {
            return string.Equals(left.path, right.path, StringComparison.Ordinal)
                && left.type == right.type
                && string.Equals(left.propertyName, right.propertyName, StringComparison.Ordinal);
        }

        private static AnimationClip LoadOrCreateClip(string clipPath, bool create)
        {
            var clip = AssetDatabase.LoadAssetAtPath<AnimationClip>(clipPath);
            if (clip != null || !create)
            {
                return clip;
            }
            clipPath = GeneratedAssetPaths.ValidateNewAssetPath(clipPath);
            var folder = Path.GetDirectoryName(clipPath)?.Replace("\\", "/") ?? "";
            AvatarPrimitiveCrudCore.EnsureAssetFolder(folder);
            clip = new AnimationClip { name = Path.GetFileNameWithoutExtension(clipPath) };
            AssetDatabase.CreateAsset(clip, clipPath);
            Undo.RegisterCreatedObjectUndo(clip, "Create animation clip");
            return clip;
        }

        private static AnimationCurve BuildCurve(JObject @params)
        {
            if (@params["constantFloat"] != null)
            {
                var value = @params["constantFloat"].Value<float>();
                RequireFinite(value, "constantFloat");
                return AnimationCurve.Constant(0f, 0f, value);
            }
            if (@params["keys"] is JArray keys && keys.Count > 0)
            {
                var keyframes = new List<Keyframe>();
                foreach (var token in keys)
                {
                    var item = token as JObject ?? throw new InvalidOperationException("Every key must be an object.");
                    var time = item["time"]?.Value<float>() ?? 0f;
                    var curveValue = item["curveValue"]?.Value<float?>()
                        ?? item["value"]?.Value<float?>()
                        ?? 0f;
                    var key = new Keyframe(time, curveValue);
                    RequireFinite(time, "key time");
                    RequireFinite(curveValue, "key value");
                    if (item["inTangent"] != null) key.inTangent = item["inTangent"].Value<float>();
                    if (item["outTangent"] != null) key.outTangent = item["outTangent"].Value<float>();
                    if (float.IsNaN(key.inTangent) || float.IsNaN(key.outTangent))
                        throw new InvalidOperationException("Key tangents cannot be NaN.");
                    if (item["inWeight"] != null) key.inWeight = ReadWeight(item["inWeight"], "inWeight");
                    if (item["outWeight"] != null) key.outWeight = ReadWeight(item["outWeight"], "outWeight");
                    if (item["weightedMode"] != null)
                    {
                        if (!Enum.TryParse(item["weightedMode"].ToString(), true, out WeightedMode mode)
                            || !Enum.IsDefined(typeof(WeightedMode), mode))
                            throw new InvalidOperationException("weightedMode must be None, In, Out or Both.");
                        key.weightedMode = mode;
                    }
                    if (keyframes.Any(existing => existing.time == time))
                        throw new InvalidOperationException("Duplicate key times are not accepted.");
                    keyframes.Add(key);
                }
                return new AnimationCurve(keyframes.OrderBy(item => item.time).ToArray());
            }
            throw new InvalidOperationException("Set curve requires constantFloat or keys.");
        }

        internal static void RequireFinite(float value, string label)
        {
            if (float.IsNaN(value) || float.IsInfinity(value)) throw new InvalidOperationException(label + " must be finite.");
        }

        private static float ReadWeight(JToken token, string label)
        {
            var value = token.Value<float>();
            RequireFinite(value, label);
            if (value < 0f || value > 1f) throw new InvalidOperationException(label + " must be between 0 and 1.");
            return value;
        }

        private static object DescribeCurve(AnimationCurve curve)
        {
            return curve == null ? null : new { preWrapMode = curve.preWrapMode.ToString(), postWrapMode = curve.postWrapMode.ToString(),
                keys = curve.keys.Select(key => new { key.time, key.value, key.inTangent, key.outTangent,
                    key.inWeight, key.outWeight, weightedMode = key.weightedMode.ToString() }).ToArray() };
        }

        internal static bool CurvesEqual(AnimationCurve expected, AnimationCurve actual)
        {
            if (expected == null || actual == null) return expected == null && actual == null;
            if (expected.preWrapMode != actual.preWrapMode || expected.postWrapMode != actual.postWrapMode || expected.length != actual.length) return false;
            var left = expected.keys; var right = actual.keys;
            for (var i = 0; i < left.Length; i++)
                if (left[i].time != right[i].time || left[i].value != right[i].value
                    || left[i].inTangent != right[i].inTangent || left[i].outTangent != right[i].outTangent
                    || left[i].inWeight != right[i].inWeight || left[i].outWeight != right[i].outWeight
                    || left[i].weightedMode != right[i].weightedMode) return false;
            return true;
        }
    }

}
