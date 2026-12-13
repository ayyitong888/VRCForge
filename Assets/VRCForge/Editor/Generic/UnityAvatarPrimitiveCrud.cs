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
using VRC.SDK3.Avatars.Components;
using VRC.SDK3.Avatars.ScriptableObjects;

namespace VRCForge.Editor
{
    internal static class AvatarPrimitiveCrudCore
    {
        internal static VRCAvatarDescriptor ResolveAvatarDescriptor(string avatarPath)
        {
            return AvatarAuthoringCrudCore.ResolveAvatarDescriptor(avatarPath);
        }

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

        internal static AnimatorController GetFxController(VRCAvatarDescriptor descriptor)
        {
            var slots = (descriptor.baseAnimationLayers ?? Array.Empty<VRCAvatarDescriptor.CustomAnimLayer>())
                .Where(layer => layer.type == VRCAvatarDescriptor.AnimLayerType.FX).ToArray();
            if (slots.Length > 1) throw new InvalidOperationException("Avatar FX layer is ambiguous; resolve duplicate FX slots before editing.");
            if (slots.Length == 0 || slots[0].animatorController == null) return null;
            if (!(slots[0].animatorController is AnimatorController controller))
                throw new InvalidOperationException("The FX slot contains an unsupported runtime controller; it will not be replaced.");
            return controller;
        }

        internal static AnimatorController ResolveAnimatorController(VRCAvatarDescriptor descriptor, JObject @params, string assetDir, string plannedPath = null)
        {
            var explicitPath = NormalizeAssetPath(@params?["controllerPath"]?.ToString() ?? @params?["fxControllerPath"]?.ToString() ?? "");
            if (!string.IsNullOrWhiteSpace(explicitPath))
            {
                var explicitController = AssetDatabase.LoadAssetAtPath<AnimatorController>(explicitPath);
                if (explicitController == null)
                {
                    throw new InvalidOperationException($"AnimatorController not found: {explicitPath}");
                }
                return explicitController;
            }

            var existing = GetFxController(descriptor);
            if (existing != null)
            {
                return existing;
            }

            return AvatarAuthoringCrudCore.EnsureFxController(descriptor, assetDir, plannedPath);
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
        toolId: "vrc_read_avatar_descriptor",
        Summary = "Read VRCAvatarDescriptor core authoring fields: viewpoint, lip sync, visemes, expressions, playable layers, and eye-look summary.",
        Access = VRCForgeCommandAccess.ReadOnly
    )]
    public static class ReadAvatarDescriptorTool
    {
        public class Parameters
        {
            [VRCForgeInput("Optional avatar hierarchy path; Unity resolves the selected/single descriptor when omitted.", IsRequired = false)] public string avatarPath { get; set; } = "";
        }

        public static object HandleCommand(JObject @params)
        {
            try
            {
                @params = @params ?? new JObject();
                var descriptor = AvatarPrimitiveCrudCore.ResolveAvatarDescriptor(@params["avatarPath"]?.ToString() ?? "");
                return VRCForgeToolResult.Completed("Read avatar descriptor.", new
                {
                    ok = true,
                    avatarPath = AvatarPrimitiveCrudCore.GetTransformPath(descriptor.transform),
                    avatarName = descriptor.name,
                    viewPosition = new { x = descriptor.ViewPosition.x, y = descriptor.ViewPosition.y, z = descriptor.ViewPosition.z },
                    lipSync = descriptor.lipSync.ToString(),
                    visemeSkinnedMeshPath = descriptor.VisemeSkinnedMesh != null ? AvatarPrimitiveCrudCore.GetTransformPath(descriptor.VisemeSkinnedMesh.transform) : "",
                    visemeBlendShapes = descriptor.VisemeBlendShapes ?? Array.Empty<string>(),
                    expressionParametersPath = AvatarPrimitiveCrudCore.AssetPath(descriptor.expressionParameters),
                    expressionsMenuPath = AvatarPrimitiveCrudCore.AssetPath(descriptor.expressionsMenu),
                    baseAnimationLayers = DescribeLayers(descriptor.baseAnimationLayers),
                    specialAnimationLayers = DescribeLayers(descriptor.specialAnimationLayers),
                    customEyeLookSettings = DescribeObject(descriptor.customEyeLookSettings, 2)
                });
            }
            catch (Exception ex)
            {
                return VRCForgeToolResult.FailedWithException($"Read avatar descriptor failed: {ex.Message}\n{ex.StackTrace}", ex);
            }
        }

        private static object[] DescribeLayers(VRCAvatarDescriptor.CustomAnimLayer[] layers)
        {
            return (layers ?? Array.Empty<VRCAvatarDescriptor.CustomAnimLayer>())
                .Select(layer => new
                {
                    type = layer.type.ToString(),
                    isDefault = layer.isDefault,
                    controllerPath = AvatarPrimitiveCrudCore.AssetPath(layer.animatorController),
                    controllerName = layer.animatorController != null ? layer.animatorController.name : ""
                })
                .Cast<object>()
                .ToArray();
        }

        private static object DescribeObject(object source, int depth)
        {
            if (source == null)
            {
                return null;
            }
            if (depth <= 0)
            {
                return source.ToString();
            }
            if (source is string || source.GetType().IsPrimitive || source.GetType().IsEnum)
            {
                return source.ToString();
            }
            if (source is UnityEngine.Object unityObject)
            {
                return new { name = unityObject.name, assetPath = AvatarPrimitiveCrudCore.AssetPath(unityObject) };
            }
            var result = new Dictionary<string, object>();
            foreach (var member in source.GetType().GetMembers(BindingFlags.Instance | BindingFlags.Public))
            {
                if (!(member is FieldInfo) && !(member is PropertyInfo))
                {
                    continue;
                }
                try
                {
                    var value = member is FieldInfo field ? field.GetValue(source) : ((PropertyInfo)member).GetValue(source);
                    result[member.Name] = DescribeObject(value, depth - 1);
                }
                catch
                {
                    // Some SDK properties are editor-only wrappers; ignore unreadable values.
                }
            }
            return result;
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_write_avatar_descriptor",
        PreviewMode = VRCForgePreviewMode.Explicit,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "when-to-use: preview or apply explicitly approved descriptor edits, including copying settings from another scene avatar with internal-reference remapping. when-NOT-to-use: do not use for inspection or assume matching hierarchy paths imply user approval. Negative example: reading a descriptor does not authorize overwriting it."
    )]
    public static class WriteAvatarDescriptorTool
    {
        public const string ToolName = "vrc_write_avatar_descriptor";

        public class Parameters
        {
            [VRCForgeInput("Optional avatar hierarchy path.", IsRequired = false)] public string avatarPath { get; set; } = "";
            [VRCForgeInput("Return the descriptor change plan without writing.", IsRequired = false)] public bool? preview { get; set; } = false;
            [VRCForgeInput("Optional source avatar hierarchy path whose complete serialized descriptor settings will be copied first; source-avatar scene references are remapped by relative hierarchy path.", IsRequired = false)] public string sourceDescriptorAvatarPath { get; set; } = "";
            [VRCForgeInput("Optional viewpoint vector object with x, y, and z.", IsRequired = false)] public object viewPosition { get; set; }
            [VRCForgeInput("Optional avatar lip-sync mode.", IsRequired = false)] public string lipSync { get; set; } = "";
            [VRCForgeInput("Optional scene path to the viseme SkinnedMeshRenderer.", IsRequired = false)] public string visemeSkinnedMeshPath { get; set; } = "";
            [VRCForgeInput("Optional viseme blendshape-name array.", IsRequired = false)] public object[] visemeBlendShapes { get; set; }
            [VRCForgeInput("Optional expression-parameters asset path.", IsRequired = false)] public string expressionParametersPath { get; set; } = "";
            [VRCForgeInput("Optional expressions-menu asset path.", IsRequired = false)] public string expressionsMenuPath { get; set; } = "";
            [VRCForgeInput("Optional base playable-layer update array.", IsRequired = false)] public object[] baseAnimationLayers { get; set; }
            [VRCForgeInput("Optional special playable-layer update array.", IsRequired = false)] public object[] specialAnimationLayers { get; set; }
            [VRCForgeInput("Optional source avatar hierarchy path whose complete Eye Look settings and scene references will be copied.", IsRequired = false)] public string eyeLookSettingsSourceAvatarPath { get; set; } = "";
            [VRCForgeInput("Optional eye-look enabled flag.", IsRequired = false)] public bool? eyeLookEnabled { get; set; }
        }

        public static object HandleCommand(JObject @params)
        {
            SavedSceneSnapshot beforeScene = null;
            var undoGroup = -1;
            var mutationStarted = false;
            var avatarPath = string.Empty;
            var descriptorGlobalObjectId = string.Empty;
            var beforeJson = string.Empty;
            var failureStage = "validation";
            bool? mutationApplied = null;
            try
            {
                @params = @params ?? new JObject();
                var descriptor = AvatarPrimitiveCrudCore.ResolveAvatarDescriptor(@params["avatarPath"]?.ToString() ?? "");
                var preview = @params["preview"]?.Value<bool?>() ?? false;
                avatarPath = AvatarPrimitiveCrudCore.GetTransformPath(descriptor.transform);
                beforeScene = ComponentCrudCore.ResolveSavedSceneFor(descriptor.gameObject);
                descriptorGlobalObjectId = GlobalObjectId.GetGlobalObjectIdSlow(descriptor).ToString();
                beforeJson = EditorJsonUtility.ToJson(descriptor);
                var plan = BuildPlan(descriptor, @params);
                var sourceDescriptor = string.IsNullOrWhiteSpace(plan.sourceDescriptorAvatarPath)
                    ? null
                    : AvatarPrimitiveCrudCore.ResolveAvatarDescriptor(plan.sourceDescriptorAvatarPath);
                var referenceRemap = sourceDescriptor == null
                    ? null
                    : BuildDescriptorReferenceRemap(sourceDescriptor, descriptor);
                var eyeLookSourceDescriptor = string.IsNullOrWhiteSpace(plan.eyeLookSettingsSourceAvatarPath)
                    ? null
                    : AvatarPrimitiveCrudCore.ResolveAvatarDescriptor(plan.eyeLookSettingsSourceAvatarPath);
                var eyeLookReferenceRemap = eyeLookSourceDescriptor == null
                    ? null
                    : ReferenceEquals(eyeLookSourceDescriptor, sourceDescriptor)
                        ? referenceRemap
                        : BuildDescriptorReferenceRemap(
                            eyeLookSourceDescriptor,
                            descriptor,
                            "customEyeLookSettings");
                if (preview)
                {
                    return VRCForgeToolResult.Completed("Preview: would write avatar descriptor fields.", new { ok = true, preview = true, plan });
                }

                var beforeSerializedState = SceneMutationJournal.CaptureSerializedComponent(descriptor);
                Undo.IncrementCurrentGroup();
                undoGroup = Undo.GetCurrentGroup();
                Undo.SetCurrentGroupName("VRCForge: Write Avatar Descriptor");
                Undo.RegisterCompleteObjectUndo(descriptor, "Write avatar descriptor");
                mutationStarted = true;
                failureStage = "unity_mutation";
                Apply(descriptor, @params, sourceDescriptor, referenceRemap, eyeLookSourceDescriptor, eyeLookReferenceRemap);
                mutationApplied = true;
                var expectedJson = EditorJsonUtility.ToJson(descriptor);

                if (string.Equals(expectedJson, beforeJson, StringComparison.Ordinal))
                {
                    Undo.RevertAllDownToGroup(undoGroup);
                    mutationStarted = false;
                    var unchangedScene = SceneObjectCopyCore.ResolveLoadedSceneSnapshot(
                        beforeScene.Scene,
                        "unchanged avatar descriptor readback");
                    var unchangedObject = SceneObjectCopyCore.ResolveUniqueGameObject(
                        unchangedScene.Scene,
                        avatarPath,
                        "unchanged avatar descriptor target");
                    var unchangedDescriptor = unchangedObject.GetComponent<VRCAvatarDescriptor>()
                        ?? throw new InvalidOperationException("Avatar descriptor unchanged readback failed.");
                    if (!string.Equals(
                            GlobalObjectId.GetGlobalObjectIdSlow(unchangedDescriptor).ToString(),
                            descriptorGlobalObjectId,
                            StringComparison.Ordinal))
                    {
                        throw new InvalidOperationException("Avatar descriptor unchanged identity readback failed.");
                    }
                    var unchangedJson = EditorJsonUtility.ToJson(unchangedDescriptor);
                    if (!string.Equals(unchangedJson, beforeJson, StringComparison.Ordinal))
                    {
                        throw new InvalidOperationException("Avatar descriptor unchanged readback was not exact.");
                    }
                    return VRCForgeToolResult.Completed("Avatar descriptor already has the requested values.", new
                    {
                        ok = true,
                        preview = false,
                        changed = false,
                        action = "write_avatar_descriptor",
                        avatarPath,
                        changedFields = plan.changedFields,
                        before = JToken.Parse(beforeJson),
                        after = JToken.Parse(unchangedJson),
                        affected = new
                        {
                            count = plan.changedFields.Count,
                            items = plan.changedFields.Take(20).ToArray(),
                            handle = descriptorGlobalObjectId
                        },
                        scenePath = beforeScene.Path,
                        sceneMutationJournalId = string.Empty,
                        coreInstanceId = SceneMutationJournal.EffectiveInstanceId,
                        sceneSaved = false,
                        verified = true,
                        saved = false,
                        inMemoryReadback = true,
                        readbackVerified = true,
                        persistedReadback = false,
                        persistenceState = "no_change",
                        readback = new { persisted = false, inMemory = true, verified = true, data = JToken.Parse(unchangedJson) },
                        mutationStarted = false,
                        committed = true,
                        commitState = "committed",
                        checkpointRecoveryRequired = false
                    });
                }

                EditorUtility.SetDirty(descriptor);
                EditorUtility.SetDirty(descriptor.gameObject);
                failureStage = "scene_mark_dirty";
                var afterScene = ComponentCrudCore.MarkSceneDirtyAndResolve(beforeScene);
                failureStage = "in_memory_readback";
                var readbackObject = SceneObjectCopyCore.ResolveUniqueGameObject(
                    afterScene.Scene,
                    avatarPath,
                    "avatar descriptor target");
                var readbackDescriptor = readbackObject.GetComponent<VRCAvatarDescriptor>();
                if (readbackDescriptor == null
                    || !string.Equals(
                        GlobalObjectId.GetGlobalObjectIdSlow(readbackDescriptor).ToString(),
                        descriptorGlobalObjectId,
                        StringComparison.Ordinal)
                    || !string.Equals(EditorJsonUtility.ToJson(readbackDescriptor), expectedJson, StringComparison.Ordinal))
                {
                    throw new InvalidOperationException("The avatar descriptor in-memory readback was not exact.");
                }
                Undo.CollapseUndoOperations(undoGroup);
                var journalEntryId = SceneMutationJournal.RecordComponentSerializedDiff(
                    ToolName,
                    "Write Avatar Descriptor",
                    afterScene.Scene,
                    readbackDescriptor,
                    beforeSerializedState);
                return VRCForgeToolResult.Completed($"Avatar descriptor updated in memory（{SceneObjectCopyCore.SceneNotSavedNotice}）.", new
                {
                    ok = true,
                    preview = false,
                    changed = true,
                    action = "write_avatar_descriptor",
                    avatarPath,
                    changedFields = plan.changedFields,
                    before = JToken.Parse(beforeJson),
                    after = JToken.Parse(EditorJsonUtility.ToJson(readbackDescriptor)),
                    affected = new
                    {
                        count = plan.changedFields.Count,
                        items = plan.changedFields.Take(20).ToArray(),
                        handle = descriptorGlobalObjectId
                    },
                    scenePath = afterScene.Path,
                    sceneMutationJournalId = journalEntryId,
                    coreInstanceId = SceneMutationJournal.EffectiveInstanceId,
                    sceneSaved = false,
                    verified = true,
                    saved = false,
                    inMemoryReadback = true,
                    readbackVerified = true,
                    persistedReadback = false,
                    persistenceState = "in_memory",
                    sceneSaveNotice = SceneObjectCopyCore.SceneNotSavedNotice,
                    readback = new { persisted = false, inMemory = true, verified = true, data = JToken.Parse(EditorJsonUtility.ToJson(readbackDescriptor)) },
                    mutationStarted = true,
                    committed = true,
                    commitState = "committed",
                    checkpointRecoveryRequired = false
                });
            }
            catch (Exception ex)
            {
                if (mutationStarted && beforeScene != null && undoGroup >= 0)
                {
                    var cleanup = ComponentCrudCore.RestoreFailedMutation(
                        undoGroup,
                        beforeScene,
                        avatarPath,
                        restoredObject =>
                        {
                            var restoredDescriptor = restoredObject.GetComponent<VRCAvatarDescriptor>();
                            return restoredDescriptor != null
                                && string.Equals(
                                    GlobalObjectId.GetGlobalObjectIdSlow(restoredDescriptor).ToString(),
                                    descriptorGlobalObjectId,
                                    StringComparison.Ordinal)
                                && string.Equals(
                                    EditorJsonUtility.ToJson(restoredDescriptor),
                                    beforeJson,
                                    StringComparison.Ordinal);
                        });
                    return ComponentCrudCore.FailedMutationResult(
                        "avatar_descriptor_failed_after_mutation",
                        "write_avatar_descriptor",
                        failureStage,
                        ex,
                        beforeScene,
                        cleanup,
                        mutationApplied);
                }
                return VRCForgeToolResult.FailedWithException($"Write avatar descriptor failed: {ex.Message}\n{ex.StackTrace}", ex);
            }
        }

        private static DescriptorPlan BuildPlan(VRCAvatarDescriptor descriptor, JObject @params)
        {
            ValidateLayerTypes(@params["baseAnimationLayers"] as JArray);
            ValidateLayerTypes(@params["specialAnimationLayers"] as JArray);
            var changed = new List<string>();
            foreach (var key in new[] { "sourceDescriptorAvatarPath", "viewPosition", "lipSync", "visemeSkinnedMeshPath", "visemeBlendShapes", "expressionParametersPath", "expressionsMenuPath", "baseAnimationLayers", "specialAnimationLayers", "eyeLookSettingsSourceAvatarPath", "eyeLookEnabled" })
            {
                if (@params[key] != null)
                {
                    changed.Add(key);
                }
            }
            var eyeLookSourcePath = string.Empty;
            var descriptorSourcePath = string.Empty;
            if (@params["sourceDescriptorAvatarPath"] != null
                && !string.IsNullOrWhiteSpace(@params["sourceDescriptorAvatarPath"].ToString()))
            {
                var sourceDescriptor = AvatarPrimitiveCrudCore.ResolveAvatarDescriptor(
                    @params["sourceDescriptorAvatarPath"].ToString());
                if (ReferenceEquals(sourceDescriptor, descriptor))
                {
                    throw new InvalidOperationException("The descriptor source and target must be different avatars.");
                }
                descriptorSourcePath = AvatarPrimitiveCrudCore.GetTransformPath(sourceDescriptor.transform);
            }
            if (@params["eyeLookSettingsSourceAvatarPath"] != null)
            {
                var sourceDescriptor = AvatarPrimitiveCrudCore.ResolveAvatarDescriptor(
                    @params["eyeLookSettingsSourceAvatarPath"]?.ToString() ?? string.Empty);
                eyeLookSourcePath = AvatarPrimitiveCrudCore.GetTransformPath(sourceDescriptor.transform);
            }
            return new DescriptorPlan
            {
                avatarPath = AvatarPrimitiveCrudCore.GetTransformPath(descriptor.transform),
                avatarName = descriptor.name,
                changedFields = changed,
                sourceDescriptorAvatarPath = descriptorSourcePath,
                eyeLookSettingsSourceAvatarPath = eyeLookSourcePath
            };
        }

        private static void Apply(
            VRCAvatarDescriptor descriptor,
            JObject @params,
            VRCAvatarDescriptor descriptorSource,
            Dictionary<string, UnityEngine.Object> referenceRemap,
            VRCAvatarDescriptor eyeLookSourceDescriptor,
            Dictionary<string, UnityEngine.Object> eyeLookReferenceRemap)
        {
            if (descriptorSource != null)
            {
                EditorUtility.CopySerialized(descriptorSource, descriptor);
                ApplyDescriptorReferenceRemap(descriptor, referenceRemap);
            }
            if (@params["viewPosition"] != null)
            {
                descriptor.ViewPosition = AvatarPrimitiveCrudCore.ReadVector3(@params["viewPosition"], descriptor.ViewPosition);
            }
            if (@params["lipSync"] != null)
            {
                descriptor.lipSync = ParseEnum(@params["lipSync"].ToString(), descriptor.lipSync);
            }
            if (@params["visemeSkinnedMeshPath"] != null)
            {
                descriptor.VisemeSkinnedMesh = ResolveSceneComponent<SkinnedMeshRenderer>(@params["visemeSkinnedMeshPath"].ToString());
            }
            if (@params["visemeBlendShapes"] is JArray visemes)
            {
                descriptor.VisemeBlendShapes = visemes.Select(item => item?.ToString() ?? "").ToArray();
            }
            if (@params["expressionParametersPath"] != null)
            {
                descriptor.expressionParameters = LoadAssetOrNull<VRCExpressionParameters>(@params["expressionParametersPath"].ToString());
            }
            if (@params["expressionsMenuPath"] != null)
            {
                descriptor.expressionsMenu = LoadAssetOrNull<VRCExpressionsMenu>(@params["expressionsMenuPath"].ToString());
            }
            if (@params["baseAnimationLayers"] is JArray baseLayers)
            {
                descriptor.baseAnimationLayers = ApplyLayers(descriptor.baseAnimationLayers, baseLayers);
            }
            if (@params["specialAnimationLayers"] is JArray specialLayers)
            {
                descriptor.specialAnimationLayers = ApplyLayers(descriptor.specialAnimationLayers, specialLayers);
            }
            if (@params["eyeLookSettingsSourceAvatarPath"] != null)
            {
                descriptor.customEyeLookSettings = eyeLookSourceDescriptor.customEyeLookSettings;
                descriptor.enableEyeLook = eyeLookSourceDescriptor.enableEyeLook;
                ApplyDescriptorReferenceRemap(descriptor, eyeLookReferenceRemap);
            }
            if (@params["eyeLookEnabled"] != null)
            {
                descriptor.enableEyeLook = @params["eyeLookEnabled"].Value<bool>();
            }
        }

        private static Dictionary<string, UnityEngine.Object> BuildDescriptorReferenceRemap(
            VRCAvatarDescriptor source,
            VRCAvatarDescriptor target,
            string propertyPrefix = null)
        {
            var remap = new Dictionary<string, UnityEngine.Object>(StringComparer.Ordinal);
            var sourceSerialized = new SerializedObject(source);
            var property = sourceSerialized.GetIterator();
            while (property.Next(true))
            {
                if (property.propertyType != SerializedPropertyType.ObjectReference
                    || property.propertyPath == "m_GameObject"
                    || property.propertyPath == "m_Script"
                    || (!string.IsNullOrEmpty(propertyPrefix)
                        && property.propertyPath != propertyPrefix
                        && !property.propertyPath.StartsWith(propertyPrefix + ".", StringComparison.Ordinal)))
                {
                    continue;
                }

                var reference = property.objectReferenceValue;
                if (reference == null)
                {
                    continue;
                }
                var mapped = RemapDescriptorReference(source, target, reference, property.propertyPath);
                if (!ReferenceEquals(mapped, reference))
                {
                    remap[property.propertyPath] = mapped;
                }
            }
            return remap;
        }

        private static UnityEngine.Object RemapDescriptorReference(
            VRCAvatarDescriptor source,
            VRCAvatarDescriptor target,
            UnityEngine.Object reference,
            string propertyPath)
        {
            Transform referencedTransform = null;
            if (reference is Component component)
            {
                referencedTransform = component.transform;
            }
            else if (reference is GameObject gameObject)
            {
                referencedTransform = gameObject.transform;
            }
            if (referencedTransform == null
                || (referencedTransform != source.transform && !referencedTransform.IsChildOf(source.transform)))
            {
                return reference;
            }

            var relativePath = AnimationUtility.CalculateTransformPath(referencedTransform, source.transform);
            var targetPath = string.IsNullOrEmpty(relativePath)
                ? AvatarPrimitiveCrudCore.GetTransformPath(target.transform)
                : AvatarPrimitiveCrudCore.GetTransformPath(target.transform) + "/" + relativePath;
            GameObject targetObject;
            try
            {
                targetObject = SceneObjectCopyCore.ResolveUniqueGameObject(
                    target.gameObject.scene,
                    targetPath,
                    "descriptor reference " + propertyPath);
            }
            catch (Exception exception)
            {
                throw new InvalidOperationException(
                    $"Descriptor reference '{propertyPath}' could not map source path '{relativePath}' to the target avatar: {exception.Message}",
                    exception);
            }

            if (reference is GameObject)
            {
                return targetObject;
            }
            if (reference is Component sourceComponent)
            {
                var sourceComponents = sourceComponent.gameObject.GetComponents(sourceComponent.GetType());
                var componentIndex = Array.IndexOf(sourceComponents, sourceComponent);
                var targetComponents = targetObject.GetComponents(sourceComponent.GetType());
                if (componentIndex < 0 || componentIndex >= targetComponents.Length || targetComponents[componentIndex] == null)
                {
                    throw new InvalidOperationException(
                        $"Descriptor reference '{propertyPath}' maps to '{relativePath}', but target component '{sourceComponent.GetType().FullName}' at index {componentIndex} is missing.");
                }
                return targetComponents[componentIndex];
            }
            return reference;
        }

        private static void ApplyDescriptorReferenceRemap(
            VRCAvatarDescriptor descriptor,
            Dictionary<string, UnityEngine.Object> referenceRemap)
        {
            if (referenceRemap == null || referenceRemap.Count == 0)
            {
                return;
            }
            var serialized = new SerializedObject(descriptor);
            serialized.Update();
            var property = serialized.GetIterator();
            while (property.Next(true))
            {
                if (property.propertyType == SerializedPropertyType.ObjectReference
                    && referenceRemap.TryGetValue(property.propertyPath, out var mapped))
                {
                    property.objectReferenceValue = mapped;
                }
            }
            serialized.ApplyModifiedProperties();
        }

        private static VRCAvatarDescriptor.CustomAnimLayer[] ApplyLayers(VRCAvatarDescriptor.CustomAnimLayer[] existing, JArray updates)
        {
            ValidateLayerTypes(updates);
            var layers = (existing ?? Array.Empty<VRCAvatarDescriptor.CustomAnimLayer>()).ToList();
            foreach (var token in updates.OfType<JObject>())
            {
                var typeText = token["type"]?.ToString() ?? "";
                if (string.IsNullOrWhiteSpace(typeText))
                {
                    throw new InvalidOperationException("Playable layer update requires type.");
                }
                var layerType = (VRCAvatarDescriptor.AnimLayerType)Enum.Parse(
                    typeof(VRCAvatarDescriptor.AnimLayerType), typeText, true);
                var index = layers.FindIndex(layer => layer.type == layerType);
                var layer = index >= 0 ? layers[index] : new VRCAvatarDescriptor.CustomAnimLayer { type = layerType };
                if (token["isDefault"] != null)
                {
                    layer.isDefault = token["isDefault"].Value<bool>();
                }
                if (token["controllerPath"] != null)
                {
                    layer.animatorController = LoadAssetOrNull<RuntimeAnimatorController>(token["controllerPath"].ToString());
                    if (layer.animatorController != null)
                    {
                        layer.isDefault = false;
                    }
                }
                if (index >= 0)
                {
                    layers[index] = layer;
                }
                else
                {
                    layers.Add(layer);
                }
            }
            return layers.ToArray();
        }

        private static void ValidateLayerTypes(JArray updates)
        {
            if (updates == null) { return; }
            foreach (var token in updates)
            {
                var update = token as JObject;
                var typeText = update?["type"]?.ToString() ?? string.Empty;
                if (string.IsNullOrWhiteSpace(typeText)
                    || !Enum.TryParse(typeText, true, out VRCAvatarDescriptor.AnimLayerType layerType)
                    || !Enum.IsDefined(typeof(VRCAvatarDescriptor.AnimLayerType), layerType))
                {
                    throw new InvalidOperationException($"Playable layer update requires a valid type: '{typeText}'.");
                }
            }
        }

        private static T ParseEnum<T>(string value, T fallback) where T : struct
        {
            return Enum.TryParse(value, true, out T parsed) ? parsed : fallback;
        }

        private static T LoadAssetOrNull<T>(string path) where T : UnityEngine.Object
        {
            var normalized = AvatarPrimitiveCrudCore.NormalizeAssetPath(path);
            if (string.IsNullOrWhiteSpace(normalized))
            {
                return null;
            }
            var asset = AssetDatabase.LoadAssetAtPath<T>(normalized);
            if (asset == null)
            {
                throw new InvalidOperationException($"Asset not found as {typeof(T).Name}: {normalized}");
            }
            return asset;
        }

        private static T ResolveSceneComponent<T>(string path) where T : Component
        {
            var normalized = ComponentCrudCore.NormalizePath(path);
            if (string.IsNullOrEmpty(normalized))
            {
                return null;
            }
            var matches = new HashSet<T>();
            foreach (var item in Resources.FindObjectsOfTypeAll<T>())
            {
                if (item != null && item.gameObject.scene.IsValid() && item.gameObject.scene.isLoaded && !EditorUtility.IsPersistent(item)
                    && ComponentCrudCore.NormalizePath(AvatarPrimitiveCrudCore.GetTransformPath(item.transform)) == normalized)
                {
                    matches.Add(item);
                }
            }
            if (matches.Count == 1) { return matches.Single(); }
            throw new InvalidOperationException(matches.Count > 1
                ? $"Scene component path is ambiguous: {path}"
                : $"Scene component not found: {path}");
        }

        private class DescriptorPlan
        {
            public string avatarPath;
            public string avatarName;
            public List<string> changedFields;
            public string sourceDescriptorAvatarPath;
            public string eyeLookSettingsSourceAvatarPath;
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

        internal static void ValidateClipBindings(GameObject root, AnimationClip clip)
        {
            if (clip == null) return;
            foreach (var binding in AnimationUtility.GetCurveBindings(clip).Concat(AnimationUtility.GetObjectReferenceCurveBindings(clip)))
                if (!AnimatorWriteDefaults.IsTimingCurve(binding)) ValidateBindingTarget(root, binding);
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

    [VRCForgeCommand(
        toolId: "vrc_manage_expression_parameters",
        PreviewMode = VRCForgePreviewMode.Explicit,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Manage existing VRCExpressionParameters entries: update, delete, rename, or reorder. Use vrc_ensure_expression_parameter for first-time create. Supports preview."
    )]
    public static class ManageExpressionParametersTool
    {
        public class Parameters
        {
            [VRCForgeInput("Parameter management action: update, delete, rename, or reorder.", IsRequired = true)] public string action { get; set; } = "";
            [VRCForgeInput("Return the parameter-management plan without writing.", IsRequired = false)] public bool? preview { get; set; } = false;
            [VRCForgeInput("Optional avatar hierarchy path.", IsRequired = false)] public string avatarPath { get; set; } = "";
            [VRCForgeInput("Existing parameter name for update, delete, or rename.", IsRequired = false)] public string parameterName { get; set; } = "";
            [VRCForgeInput("New parameter name for rename.", IsRequired = false)] public string newName { get; set; } = "";
            [VRCForgeInput("Ordered parameter-name array for reorder.", IsRequired = false)] public object[] orderNames { get; set; }
            [VRCForgeInput("Optional expression parameter value type for update.", IsRequired = false)] public string valueType { get; set; } = "";
            [VRCForgeInput("Optional expression parameter default value for update.", IsRequired = false)] public float? defaultValue { get; set; }
            [VRCForgeInput("Optional persisted flag for update.", IsRequired = false)] public bool? saved { get; set; }
            [VRCForgeInput("Optional network-synchronization flag for update.", IsRequired = false)] public bool? networkSynced { get; set; }
        }

        public static object HandleCommand(JObject @params)
        {
            var mutationStarted = false;
            try
            {
                @params = @params ?? new JObject();
                var action = NormalizeAction(@params["action"]?.ToString() ?? "");
                var preview = @params["preview"]?.Value<bool?>() ?? false;
                var descriptor = AvatarPrimitiveCrudCore.ResolveAvatarDescriptor(@params["avatarPath"]?.ToString() ?? "");
                var asset = descriptor.expressionParameters ?? throw new InvalidOperationException("Avatar has no VRCExpressionParameters asset.");
                var plan = BuildPlan(action, descriptor, asset, @params);
                if (preview)
                {
                    return VRCForgeToolResult.Completed($"Preview: would manage expression parameters ({action}).", new { ok = true, preview = true, plan });
                }
                var before = DescribeParameters(asset);
                var persistenceBefore = ExpressionWritePersistence.Capture(asset);

                mutationStarted = true;
                Undo.RegisterCompleteObjectUndo(asset, "Manage expression parameters");
                Apply(action, asset, @params);
                EditorUtility.SetDirty(asset);
                var persistedReadback = ExpressionWritePersistence.SaveAndVerify(persistenceBefore, asset, descriptor, false, false, new[] { AssetDatabase.GetAssetPath(asset) });
                var assetPath = AssetDatabase.GetAssetPath(asset);
                AssetDatabase.ImportAsset(
                    assetPath,
                    ImportAssetOptions.ForceSynchronousImport | ImportAssetOptions.ForceUpdate);
                var readbackAsset = AssetDatabase.LoadAssetAtPath<VRCExpressionParameters>(assetPath);
                if (readbackAsset == null)
                {
                    throw new InvalidOperationException("Expression parameter asset readback failed.");
                }
                var after = DescribeParameters(readbackAsset);
                return VRCForgeToolResult.Completed($"Expression parameter action '{action}' completed.", new
                {
                    ok = true,
                    preview = false,
                    schema = "vrcforge.expression_write.v1", verified = true, persistedReadback = true,
                    committed = true, commitState = "committed", mutationStarted = true, mutationApplied = true,
                    readback = persistedReadback,
                    action,
                    assetPath,
                    parameterCount = after.Count,
                    before,
                    after,
                    affected = JObject.FromObject(persistedReadback)["affected"]
                });
            }
            catch (Exception ex)
            {
                return VRCForgeToolResult.FailedWithException($"Manage expression parameters failed: {ex.Message}\n{ex.StackTrace}", ex, new { schema = "vrcforge.expression_write.v1", verified = false, mutationStarted, commitState = mutationStarted ? "unknown" : "not_started", checkpointRecoveryRequired = mutationStarted });
            }
        }

        private sealed class ParameterState
        {
            public string name;
            public string valueType;
            public float defaultValue;
            public bool saved;
            public bool networkSynced;
        }

        private static List<ParameterState> DescribeParameters(VRCExpressionParameters asset)
        {
            return (asset.parameters ?? Array.Empty<VRCExpressionParameters.Parameter>())
                .Where(parameter => parameter != null)
                .Select(parameter => new ParameterState
                {
                    name = parameter.name,
                    valueType = parameter.valueType.ToString(),
                    defaultValue = parameter.defaultValue,
                    saved = parameter.saved,
                    networkSynced = parameter.networkSynced
                })
                .ToList();
        }

        private static string NormalizeAction(string value)
        {
            var action = (value ?? "").Trim().ToLowerInvariant().Replace("-", "_");
            if (action == "remove") return "delete";
            if (action == "set" || action == "edit") return "update";
            if (!new[] { "update", "delete", "rename", "reorder" }.Contains(action))
            {
                throw new InvalidOperationException("action must be one of: update, delete, rename, reorder.");
            }
            return action;
        }

        private static object BuildPlan(string action, VRCAvatarDescriptor descriptor, VRCExpressionParameters asset, JObject @params)
        {
            ValidateRequest(action, asset, @params);
            return new
            {
                action,
                avatarPath = AvatarPrimitiveCrudCore.GetTransformPath(descriptor.transform),
                avatarName = descriptor.name,
                assetPath = AssetDatabase.GetAssetPath(asset),
                parameterName = @params["parameterName"]?.ToString() ?? "",
                newName = @params["newName"]?.ToString() ?? "",
                orderNames = (@params["orderNames"] as JArray)?.Select(item => item.ToString()).ToArray() ?? Array.Empty<string>(),
                currentCount = asset.parameters?.Length ?? 0
            };
        }

        private static void Apply(string action, VRCExpressionParameters asset, JObject @params)
        {
            ValidateRequest(action, asset, @params);
            var parameters = asset.parameters?.Where(item => item != null).ToList() ?? new List<VRCExpressionParameters.Parameter>();
            var name = (@params["parameterName"]?.ToString() ?? "").Trim();
            if (action != "reorder" && string.IsNullOrWhiteSpace(name))
            {
                throw new InvalidOperationException("parameterName is required.");
            }
            var index = parameters.FindIndex(item => item.name == name);
            if (action != "reorder" && index < 0)
            {
                throw new InvalidOperationException($"Expression parameter not found: {name}");
            }
            if (action == "delete")
            {
                parameters.RemoveAt(index);
            }
            else if (action == "rename")
            {
                var newName = (@params["newName"]?.ToString() ?? "").Trim();
                if (string.IsNullOrWhiteSpace(newName)) throw new InvalidOperationException("newName is required.");
                var item = parameters[index];
                item.name = newName;
                parameters[index] = item;
            }
            else if (action == "update")
            {
                var item = parameters[index];
                if (@params["valueType"] != null) item.valueType = AvatarAuthoringCrudCore.ParseExpressionParameterType(@params["valueType"].ToString());
                if (@params["defaultValue"] != null) item.defaultValue = @params["defaultValue"].Value<float>();
                if (@params["saved"] != null) item.saved = @params["saved"].Value<bool>();
                if (@params["networkSynced"] != null) item.networkSynced = @params["networkSynced"].Value<bool>();
                parameters[index] = item;
            }
            else if (action == "reorder")
            {
                var orderNames = (@params["orderNames"] as JArray)?.Select(item => item.ToString()).Where(item => !string.IsNullOrWhiteSpace(item)).ToList()
                    ?? new List<string>();
                if (orderNames.Count == 0)
                {
                    throw new InvalidOperationException("orderNames is required for reorder.");
                }
                var byName = parameters.ToDictionary(item => item.name, item => item);
                var ordered = new List<VRCExpressionParameters.Parameter>();
                foreach (var orderedName in orderNames)
                {
                    if (!byName.TryGetValue(orderedName, out var item))
                    {
                        throw new InvalidOperationException($"Cannot reorder: parameter not found: {orderedName}");
                    }
                    ordered.Add(item);
                }
                ordered.AddRange(parameters.Where(item => !orderNames.Contains(item.name)));
                parameters = ordered;
            }
            asset.parameters = parameters.ToArray();
        }

        private static void ValidateRequest(string action, VRCExpressionParameters asset, JObject args)
        {
            var parameters = (asset.parameters ?? Array.Empty<VRCExpressionParameters.Parameter>())
                .Where(item => item != null).ToArray();
            if (action == "reorder")
            {
                var order = (args["orderNames"] as JArray)?.Select(item => item.ToString()).ToArray() ?? Array.Empty<string>();
                if (order.Length == 0 || order.Distinct(StringComparer.Ordinal).Count() != order.Length)
                    throw new InvalidOperationException("orderNames must contain unique parameter names.");
                if (parameters.Select(item => item.name).Distinct(StringComparer.Ordinal).Count() != parameters.Length)
                    throw new InvalidOperationException("Expression parameter names are ambiguous; reorder requires unique names.");
                foreach (var name in order)
                    if (!parameters.Any(item => item.name == name)) throw new InvalidOperationException("Cannot reorder: parameter not found: " + name);
                return;
            }
            var target = (args["parameterName"]?.ToString() ?? "").Trim();
            if (string.IsNullOrWhiteSpace(target) || parameters.Count(item => item.name == target) != 1)
                throw new InvalidOperationException("Expression parameter name is missing or ambiguous: " + target);
            if (action == "rename")
            {
                var renamed = (args["newName"]?.ToString() ?? "").Trim();
                if (string.IsNullOrWhiteSpace(renamed)) throw new InvalidOperationException("newName is required.");
                if (renamed != target && parameters.Any(item => item.name == renamed))
                    throw new InvalidOperationException("Expression parameter name already exists: " + renamed);
            }
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_manage_expression_menu",
        PreviewMode = VRCForgePreviewMode.Explicit,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Manage VRCExpressionsMenu controls: create, update, delete, or reorder controls in a root menu or submenu. Supports preview."
    )]
    public static class ManageExpressionMenuTool
    {
        public class Parameters
        {
            [VRCForgeInput("Menu management action: create, update, delete, or reorder.", IsRequired = true)] public string action { get; set; } = "";
            [VRCForgeInput("Return the menu-management plan without writing.", IsRequired = false)] public bool? preview { get; set; } = false;
            [VRCForgeInput("Optional avatar hierarchy path.", IsRequired = false)] public string avatarPath { get; set; } = "";
            [VRCForgeInput("Asset directory for a newly created root or submenu.", IsRequired = false)] public string assetDir { get; set; } = "";
            [VRCForgeInput("Submenu control-name hierarchy from the Avatar root expression menu, e.g. Clothing/Casual; empty means root. Not an Assets/... asset path. Use subMenuAssetPath to assign a submenu asset.", IsRequired = false)] public string menuPath { get; set; } = "";
            [VRCForgeInput("Existing or new control name.", IsRequired = false)] public string controlName { get; set; } = "";
            [VRCForgeInput("Optional existing control index.", IsRequired = false)] public int? controlIndex { get; set; }
            [VRCForgeInput("Optional new control name.", IsRequired = false)] public string newName { get; set; } = "";
            [VRCForgeInput("Optional expression-menu control type.", IsRequired = false)] public string controlType { get; set; } = "";
            [VRCForgeInput("Optional control float value.", IsRequired = false)] public float? controlFloat { get; set; }
            [VRCForgeInput("Optional compatibility control value.", IsRequired = false)] public float? value { get; set; }
            [VRCForgeInput("Optional bound expression parameter name.", IsRequired = false)] public string parameterName { get; set; } = "";
            [VRCForgeInput("Optional icon asset path.", IsRequired = false)] public string iconAssetPath { get; set; } = "";
            [VRCForgeInput("Optional submenu asset path.", IsRequired = false)] public string subMenuAssetPath { get; set; } = "";
            [VRCForgeInput("Create a submenu when one is not assigned.", IsRequired = false)] public bool? createSubMenu { get; set; }
            [VRCForgeInput("Optional submenu parameter-name array.", IsRequired = false)] public object[] subParameters { get; set; }
            [VRCForgeInput("Ordered control-name array for reorder.", IsRequired = false)] public object[] orderNames { get; set; }
            [VRCForgeInput("Exact root, existing owner, and new menu asset paths returned by the approved preview.", IsRequired = false)] public string[] expectedPlanAssetPaths { get; set; } = Array.Empty<string>();
        }

        public static object HandleCommand(JObject @params)
        {
            var mutationStarted = false;
            try
            {
                @params = @params ?? new JObject();
                var action = NormalizeAction(@params["action"]?.ToString() ?? "");
                var preview = @params["preview"]?.Value<bool?>() ?? false;
                var descriptor = AvatarPrimitiveCrudCore.ResolveAvatarDescriptor(@params["avatarPath"]?.ToString() ?? "");
                var assetDir = AvatarPrimitiveCrudCore.NormalizeAssetDir(@params["assetDir"]?.ToString(), descriptor.name, GeneratedAssetPaths.Menus);
                var root = descriptor.expressionsMenu;
                var rootMenuAssetPath = root != null ? AssetDatabase.GetAssetPath(root)
                    : GeneratedAssetPaths.UniqueAssetPath($"{assetDir}/{AvatarPrimitiveCrudCore.Sanitize(descriptor.name, "Avatar")}_ExpressionsMenu.asset");
                var normalizedMenuPath = AvatarPrimitiveCrudCore.NormalizePath(@params["menuPath"]?.ToString() ?? "");
                var newMenuAssetPaths = PlanMenuAssetPaths(action, root, normalizedMenuPath, @params, assetDir, rootMenuAssetPath);
                var plan = BuildPlan(action, descriptor, root, @params, assetDir, rootMenuAssetPath, newMenuAssetPaths);
                if (preview)
                {
                    return VRCForgeToolResult.Completed($"Preview: would manage expression menu ({action}).", new { ok = true, preview = true, plan });
                }

                var expectedPlanAssetPaths = (@params["expectedPlanAssetPaths"] as JArray)?.Values<string>()
                    .Where(path => !string.IsNullOrWhiteSpace(path)).Distinct(StringComparer.Ordinal)
                    .OrderBy(path => path, StringComparer.Ordinal).ToArray() ?? Array.Empty<string>();
                var actualPlanAssetPaths = (JObject.FromObject(plan)["plannedAssetPaths"] as JArray)
                    ?.Values<string>().Where(path => !string.IsNullOrWhiteSpace(path))
                    .Distinct(StringComparer.Ordinal).OrderBy(path => path, StringComparer.Ordinal).ToArray()
                    ?? Array.Empty<string>();
                if (expectedPlanAssetPaths.Length == 0
                    || !expectedPlanAssetPaths.SequenceEqual(actualPlanAssetPaths, StringComparer.Ordinal))
                {
                    throw new InvalidOperationException("The approved expression-menu asset plan changed; preview and approve the exact current paths.");
                }

                var rootWasMissing = root == null;
                ExpressionWritePersistence.RequireCleanSceneForNewReference(descriptor, rootWasMissing);
                var persistenceBefore = ExpressionWritePersistence.Capture(root);
                var before = DescribeMenu(TryResolveMenu(root, normalizedMenuPath));

                mutationStarted = true;
                if (root == null)
                {
                    root = AvatarAuthoringCrudCore.EnsureRootMenuAsset(descriptor, assetDir, rootMenuAssetPath);
                }
                var plannedMenuPaths = new Queue<string>(newMenuAssetPaths);
                var target = ResolveMenu(root, normalizedMenuPath, create: action == "create", assetDir: assetDir, plannedMenuPaths: plannedMenuPaths);
                Undo.RegisterCompleteObjectUndo(target, "Manage expression menu");
                Apply(action, target, @params, assetDir, plannedMenuPaths);
                var persistedReadback = ExpressionWritePersistence.SaveAndVerify(persistenceBefore, root, descriptor, rootWasMissing, true, actualPlanAssetPaths, target);
                var rootAssetPath = AssetDatabase.GetAssetPath(root);
                AssetDatabase.ImportAsset(rootAssetPath, ImportAssetOptions.ForceSynchronousImport);
                var readbackRoot = AssetDatabase.LoadAssetAtPath<VRCExpressionsMenu>(rootAssetPath);
                if (readbackRoot == null)
                {
                    throw new InvalidOperationException($"Expression menu readback failed: {rootAssetPath}");
                }
                var readbackTarget = ResolveMenu(readbackRoot, normalizedMenuPath, create: false, assetDir: assetDir, plannedMenuPaths: null);
                var after = DescribeMenu(readbackTarget);
                var completedMessage = rootWasMissing
                    ? $"Expression menu action '{action}' completed（{SceneObjectCopyCore.SceneNotSavedNotice}）."
                    : $"Expression menu action '{action}' completed.";
                return VRCForgeToolResult.Completed(completedMessage, new
                {
                    ok = true,
                    preview = false,
                    schema = "vrcforge.expression_write.v1",
                    verified = true,
                    sceneSaved = false,
                    inMemoryReadback = rootWasMissing,
                    readbackVerified = true,
                    persistedReadback = !rootWasMissing,
                    persistenceState = rootWasMissing ? "in_memory" : "persisted",
                    sceneSaveNotice = rootWasMissing ? SceneObjectCopyCore.SceneNotSavedNotice : string.Empty,
                    committed = true, commitState = "committed", mutationStarted = true, mutationApplied = true,
                    readback = persistedReadback,
                    action,
                    rootMenuPath = rootAssetPath,
                    menuPath = @params["menuPath"]?.ToString() ?? "",
                    controlCount = readbackTarget.controls?.Count ?? 0,
                    before,
                    after,
                    affected = JObject.FromObject(persistedReadback)["affected"]
                });
            }
            catch (Exception ex)
            {
                return VRCForgeToolResult.FailedWithException($"Manage expression menu failed: {ex.Message}\n{ex.StackTrace}", ex, new { schema = "vrcforge.expression_write.v1", verified = false, mutationStarted, commitState = mutationStarted ? "unknown" : "not_started", checkpointRecoveryRequired = mutationStarted });
            }
        }

        private static string NormalizeAction(string value)
        {
            var action = (value ?? "").Trim().ToLowerInvariant().Replace("-", "_");
            if (action == "add") return "create";
            if (action == "remove") return "delete";
            if (action == "set" || action == "edit") return "update";
            if (!new[] { "create", "update", "delete", "reorder" }.Contains(action))
            {
                throw new InvalidOperationException("action must be one of: create, update, delete, reorder.");
            }
            return action;
        }

        private static object BuildPlan(string action, VRCAvatarDescriptor descriptor, VRCExpressionsMenu root, JObject @params, string assetDir, string rootMenuAssetPath, List<string> newMenuAssetPaths)
        {
            var requestedPath = AvatarPrimitiveCrudCore.NormalizePath(@params["menuPath"]?.ToString() ?? "");
            var targetMenu = TryResolveMenu(root, requestedPath);
            var existingParent = root;
            var prefix = "";
            foreach (var part in requestedPath.Split(new[] { '/' }, StringSplitOptions.RemoveEmptyEntries))
            {
                prefix = string.IsNullOrEmpty(prefix) ? part : prefix + "/" + part;
                var resolved = TryResolveMenu(root, prefix);
                if (resolved == null) break;
                existingParent = resolved;
            }
            var checkpointAssetPaths = existingParent != null ? new[] { AssetDatabase.GetAssetPath(existingParent) } : Array.Empty<string>();
            var plannedAssetPaths = new[] { rootMenuAssetPath }.Concat(checkpointAssetPaths).Concat(newMenuAssetPaths)
                .Concat(root == null ? new[] { descriptor.gameObject.scene.path } : Array.Empty<string>())
                .Where(path => !string.IsNullOrWhiteSpace(path)).Distinct(StringComparer.Ordinal)
                .OrderBy(path => path, StringComparer.Ordinal).ToArray();
            return new
            {
                action,
                avatarPath = AvatarPrimitiveCrudCore.GetTransformPath(descriptor.transform),
                avatarName = descriptor.name,
                rootMenuPath = rootMenuAssetPath,
                targetMenuAssetPath = targetMenu != null ? AssetDatabase.GetAssetPath(targetMenu) : "",
                targetMenuExists = targetMenu != null,
                checkpointAssetPaths,
                plannedAssetPaths,
                assetDir,
                newMenuAssetPaths,
                menuPath = @params["menuPath"]?.ToString() ?? "",
                controlName = @params["controlName"]?.ToString() ?? "",
                controlIndex = @params["controlIndex"]?.Value<int?>(),
                currentRootControlCount = root?.controls?.Count ?? 0
            };
        }

        private static List<string> PlanMenuAssetPaths(string action, VRCExpressionsMenu root, string menuPath,
            JObject @params, string assetDir, string rootMenuAssetPath)
        {
            if (action == "create" || action == "update") ValidateControlAssets(@params);
            var reserved = new List<string> { rootMenuAssetPath };
            var current = root;
            foreach (var raw in menuPath.Split(new[] { '/' }, StringSplitOptions.RemoveEmptyEntries))
            {
                var part = raw.Trim();
                var existing = (current?.controls ?? new List<VRCExpressionsMenu.Control>()).SingleOrDefault(item => item != null && item.name == part && item.type == VRCExpressionsMenu.Control.ControlType.SubMenu && item.subMenu != null);
                if (existing != null)
                {
                    current = existing.subMenu;
                    continue;
                }
                if (action != "create") throw new InvalidOperationException($"Submenu control '{part}' not found in menuPath '{menuPath}'. menuPath is a control-name hierarchy from the root menu (for example Clothing/Casual), not an Assets/... asset path. Read the Avatar expression menu to select an existing submenu, or use an empty menuPath for the root.");
                GeneratedAssetPaths.ReserveAssetPath($"{assetDir}/{AvatarPrimitiveCrudCore.Sanitize(part, "Menu")}_SubMenu.asset", reserved, GeneratedAssetPaths.UniqueAssetPath);
                current = null;
            }
            if (action == "update" || action == "delete")
                ResolveControlIndex(current ?? throw new InvalidOperationException("Expression menu was not found."), @params);
            if (action == "reorder") ValidateReorder(current, @params);
            if ((action == "create" || action == "update") && @params["createSubMenu"]?.Value<bool?>() == true)
            {
                var control = action == "update" && current != null ? current.controls[ResolveControlIndex(current, @params)] : null;
                var submenu = @params["subMenuAssetPath"] != null
                    ? LoadAssetOrNull<VRCExpressionsMenu>(@params["subMenuAssetPath"].ToString()) : control?.subMenu;
                if (submenu == null)
                {
                    var name = @params["newName"]?.ToString() ?? @params["controlName"]?.ToString();
                    if (string.IsNullOrWhiteSpace(name)) name = control?.name;
                    GeneratedAssetPaths.ReserveAssetPath($"{assetDir}/{AvatarPrimitiveCrudCore.Sanitize(name, "Menu")}_SubMenu.asset", reserved, GeneratedAssetPaths.UniqueAssetPath);
                }
            }
            return reserved.Skip(1).ToList();
        }

        private static VRCExpressionsMenu ResolveMenu(VRCExpressionsMenu root, string menuPath, bool create, string assetDir, Queue<string> plannedMenuPaths)
        {
            if (root == null)
            {
                throw new InvalidOperationException("Avatar has no expressions menu.");
            }
            if (root.controls == null)
            {
                root.controls = new List<VRCExpressionsMenu.Control>();
            }
            var current = root;
            foreach (var raw in menuPath.Split(new[] { '/' }, StringSplitOptions.RemoveEmptyEntries))
            {
                var part = raw.Trim();
                var existing = (current?.controls ?? new List<VRCExpressionsMenu.Control>()).SingleOrDefault(item => item != null && item.name == part && item.type == VRCExpressionsMenu.Control.ControlType.SubMenu && item.subMenu != null);
                if (existing != null)
                {
                    current = existing.subMenu;
                    if (current.controls == null) current.controls = new List<VRCExpressionsMenu.Control>();
                    continue;
                }
                if (!create)
                {
                    throw new InvalidOperationException($"Submenu control '{part}' not found in menuPath '{menuPath}'. menuPath is a control-name hierarchy from the root menu (for example Clothing/Casual), not an Assets/... asset path. Read the Avatar expression menu to select an existing submenu, or use an empty menuPath for the root.");
                }
                AvatarPrimitiveCrudCore.EnsureAssetFolder(assetDir);
                var sub = ScriptableObject.CreateInstance<VRCExpressionsMenu>();
                sub.controls = new List<VRCExpressionsMenu.Control>();
                var subPath = plannedMenuPaths.Dequeue();
                AssetDatabase.CreateAsset(sub, subPath);
                Undo.RegisterCreatedObjectUndo(sub, "Create submenu");
                current.controls.Add(new VRCExpressionsMenu.Control { name = part, type = VRCExpressionsMenu.Control.ControlType.SubMenu, subMenu = sub });
                current = sub;
            }
            return current;
        }

        private static VRCExpressionsMenu TryResolveMenu(VRCExpressionsMenu root, string menuPath)
        {
            var current = root;
            if (current == null)
            {
                return null;
            }
            foreach (var raw in menuPath.Split(new[] { '/' }, StringSplitOptions.RemoveEmptyEntries))
            {
                var part = raw.Trim();
                var control = (current?.controls ?? new List<VRCExpressionsMenu.Control>()).SingleOrDefault(item => item != null && item.name == part && item.type == VRCExpressionsMenu.Control.ControlType.SubMenu && item.subMenu != null);
                if (control == null)
                {
                    return null;
                }
                current = control.subMenu;
            }
            return current;
        }

        private static JToken DescribeMenu(VRCExpressionsMenu menu)
        {
            if (menu == null)
            {
                return new JObject { ["exists"] = false };
            }
            return new JObject
            {
                ["exists"] = true,
                ["assetPath"] = AssetDatabase.GetAssetPath(menu),
                ["value"] = JToken.Parse(EditorJsonUtility.ToJson(menu))
            };
        }

        private static HashSet<string> CollectMenuAssetPaths(VRCExpressionsMenu root)
        {
            var paths = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            var visited = new HashSet<int>();
            var pending = new Stack<VRCExpressionsMenu>();
            if (root != null)
            {
                pending.Push(root);
            }
            while (pending.Count > 0)
            {
                var menu = pending.Pop();
                if (menu == null || !visited.Add(menu.GetInstanceID()))
                {
                    continue;
                }
                var path = AssetDatabase.GetAssetPath(menu);
                if (!string.IsNullOrWhiteSpace(path))
                {
                    paths.Add(path);
                }
                foreach (var control in menu.controls ?? new List<VRCExpressionsMenu.Control>())
                {
                    if (control?.subMenu != null)
                    {
                        pending.Push(control.subMenu);
                    }
                }
            }
            return paths;
        }

        private static void Apply(string action, VRCExpressionsMenu menu, JObject @params, string assetDir, Queue<string> plannedMenuPaths)
        {
            if (menu.controls == null)
            {
                menu.controls = new List<VRCExpressionsMenu.Control>();
            }
            if (action == "reorder")
            {
                Reorder(menu, @params);
                return;
            }
            if (action == "create")
            {
                menu.controls.Add(BuildControl(@params, assetDir, existing: null, plannedMenuPaths: plannedMenuPaths));
                return;
            }
            var index = ResolveControlIndex(menu, @params);
            if (action == "delete")
            {
                menu.controls.RemoveAt(index);
                return;
            }
            if (action == "update")
            {
                menu.controls[index] = BuildControl(@params, assetDir, menu.controls[index], plannedMenuPaths);
            }
        }

        private static int ResolveControlIndex(VRCExpressionsMenu menu, JObject @params)
        {
            if (@params["controlIndex"] != null)
            {
                var index = @params["controlIndex"].Value<int>();
                if (index < 0 || index >= menu.controls.Count)
                {
                    throw new InvalidOperationException($"controlIndex {index} out of range.");
                }
                return index;
            }
            var name = (@params["controlName"]?.ToString() ?? "").Trim();
            if (string.IsNullOrWhiteSpace(name))
            {
                throw new InvalidOperationException("controlName or controlIndex is required.");
            }
            var match = menu.controls.FindIndex(control => control != null && control.name == name);
            if (match < 0)
            {
                throw new InvalidOperationException($"Control not found: {name}");
            }
            if (menu.controls.Count(control => control != null && control.name == name) != 1)
                throw new InvalidOperationException("Expression control name is ambiguous: " + name);
            return match;
        }

        private static VRCExpressionsMenu.Control BuildControl(JObject @params, string assetDir, VRCExpressionsMenu.Control existing, Queue<string> plannedMenuPaths)
        {
            // Preserve SDK fields while constructing a replacement. All edits below replace
            // fields or arrays; none mutate the original control's referenced objects.
            var control = existing == null ? new VRCExpressionsMenu.Control()
                : (VRCExpressionsMenu.Control)typeof(object)
                    .GetMethod("MemberwiseClone", BindingFlags.Instance | BindingFlags.NonPublic)
                    .Invoke(existing, null);
            var name = @params["newName"]?.ToString() ?? @params["controlName"]?.ToString();
            if (!string.IsNullOrWhiteSpace(name)) control.name = name.Trim();
            if (@params["controlType"] != null)
            {
                control.type = ParseControlType(@params["controlType"].ToString());
            }
            if (@params["controlFloat"] != null) control.value = @params["controlFloat"].Value<float>();
            if (@params["value"] != null) control.value = @params["value"].Value<float>();
            if (@params["parameterName"] != null)
            {
                var parameterName = @params["parameterName"].ToString().Trim();
                control.parameter = string.IsNullOrWhiteSpace(parameterName)
                    ? null
                    : new VRCExpressionsMenu.Control.Parameter { name = parameterName };
            }
            if (@params["iconAssetPath"] != null)
            {
                control.icon = LoadAssetOrNull<Texture2D>(@params["iconAssetPath"].ToString());
            }
            if (@params["subMenuAssetPath"] != null)
            {
                control.subMenu = LoadAssetOrNull<VRCExpressionsMenu>(@params["subMenuAssetPath"].ToString());
            }
            if (@params["subParameters"] is JArray subParameters)
            {
                SetSubParameters(control, subParameters.Select(item => item.ToString()).ToArray());
            }
            if (@params["createSubMenu"]?.Value<bool?>() == true && control.subMenu == null)
            {
                AvatarPrimitiveCrudCore.EnsureAssetFolder(assetDir);
                var sub = ScriptableObject.CreateInstance<VRCExpressionsMenu>();
                sub.controls = new List<VRCExpressionsMenu.Control>();
                var subPath = plannedMenuPaths.Dequeue();
                AssetDatabase.CreateAsset(sub, subPath);
                Undo.RegisterCreatedObjectUndo(sub, "Create submenu");
                control.subMenu = sub;
                control.type = VRCExpressionsMenu.Control.ControlType.SubMenu;
            }
            return control;
        }

        private static void ValidateControlAssets(JObject @params)
        {
            if (@params["iconAssetPath"] != null)
                LoadAssetOrNull<Texture2D>(@params["iconAssetPath"].ToString());
            if (@params["subMenuAssetPath"] != null)
                LoadAssetOrNull<VRCExpressionsMenu>(@params["subMenuAssetPath"].ToString());
        }

        private static VRCExpressionsMenu.Control.ControlType ParseControlType(string value)
        {
            return Enum.TryParse(value, true, out VRCExpressionsMenu.Control.ControlType parsed)
                ? parsed
                : VRCExpressionsMenu.Control.ControlType.Toggle;
        }

        private static T LoadAssetOrNull<T>(string path) where T : UnityEngine.Object
        {
            var normalized = AvatarPrimitiveCrudCore.NormalizeAssetPath(path);
            if (string.IsNullOrWhiteSpace(normalized))
            {
                return null;
            }
            var asset = AssetDatabase.LoadAssetAtPath<T>(normalized);
            if (asset == null)
            {
                throw new InvalidOperationException($"Asset not found as {typeof(T).Name}: {normalized}");
            }
            return asset;
        }

        private static void SetSubParameters(VRCExpressionsMenu.Control control, string[] names)
        {
            var flags = BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic;
            var member = (MemberInfo)control.GetType().GetField("subParameters", flags)
                ?? control.GetType().GetProperty("subParameters", flags);
            if (member == null)
            {
                throw new InvalidOperationException("Installed VRC SDK control type has no subParameters member.");
            }
            var memberType = member is FieldInfo field ? field.FieldType : ((PropertyInfo)member).PropertyType;
            var elementType = memberType.IsArray ? memberType.GetElementType() : typeof(VRCExpressionsMenu.Control.Parameter);
            var array = Array.CreateInstance(elementType, names.Length);
            for (var i = 0; i < names.Length; i++)
            {
                var item = Activator.CreateInstance(elementType);
                var nameMember = (MemberInfo)elementType.GetField("name", flags) ?? elementType.GetProperty("name", flags);
                if (nameMember is FieldInfo nameField) nameField.SetValue(item, names[i]);
                else if (nameMember is PropertyInfo nameProperty && nameProperty.CanWrite) nameProperty.SetValue(item, names[i]);
                array.SetValue(item, i);
            }
            if (member is FieldInfo setField) setField.SetValue(control, array);
            else ((PropertyInfo)member).SetValue(control, array);
        }

        private static void Reorder(VRCExpressionsMenu menu, JObject @params)
        {
            ValidateReorder(menu, @params);
            var orderNames = (@params["orderNames"] as JArray)?.Select(item => item.ToString()).ToList() ?? new List<string>();
            if (orderNames.Count == 0)
            {
                throw new InvalidOperationException("orderNames is required for reorder.");
            }
            var remaining = menu.controls.ToList();
            var ordered = new List<VRCExpressionsMenu.Control>();
            foreach (var name in orderNames)
            {
                var index = remaining.FindIndex(control => control != null && control.name == name);
                if (index < 0)
                {
                    throw new InvalidOperationException($"Cannot reorder: control not found: {name}");
                }
                ordered.Add(remaining[index]);
                remaining.RemoveAt(index);
            }
            ordered.AddRange(remaining);
            menu.controls = ordered;
        }

        private static void ValidateReorder(VRCExpressionsMenu menu, JObject args)
        {
            var names = (args["orderNames"] as JArray)?.Select(item => item.ToString()).ToArray() ?? Array.Empty<string>();
            if (names.Length == 0 || names.Distinct(StringComparer.Ordinal).Count() != names.Length)
                throw new InvalidOperationException("orderNames must contain unique control names.");
            foreach (var name in names)
                if ((menu?.controls ?? new List<VRCExpressionsMenu.Control>()).Count(item => item != null && item.name == name) != 1)
                    throw new InvalidOperationException("Expression control name is missing or ambiguous: " + name);
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_manage_fx_animator",
        PreviewMode = VRCForgePreviewMode.Explicit,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Manage one FX AnimatorController edit or an ordered edits batch on one existing controller. When to use: exact state and transition authoring. When NOT to use: multiple controllers, deleting referenced parameters, or silently creating batch motion assets. Supports preview."
    )]
    public static class ManageFxAnimatorTool
    {
        private const int MaxAnimatorControllerBackupBytes = 32 * 1024 * 1024;

        public class Parameters
        {
            [VRCForgeInput("Optional ordered batch on one existing controller and existing layers; mutually exclusive with single edit fields. At most 128 edits and 512 KiB.", IsRequired = false)] public object[] edits { get; set; }
            [VRCForgeInput("For batch motion attachment: actual scene Animator root hierarchy path. Validate motion bindings relative to this root before any controller write.", IsRequired = false)] public string animatorRootPath { get; set; } = "";
            [VRCForgeInput("For batch motion attachment only: true explicitly authors controller assets without a scene target. Does not validate a scene effect; mutually exclusive with animatorRootPath.", IsRequired = false)] public bool? assetOnly { get; set; } = false;
            [VRCForgeInput("FX animator action; required when edits is absent.", IsRequired = false)] public string action { get; set; } = "";
            [VRCForgeInput("Return the FX animator change plan without writing.", IsRequired = false)] public bool? preview { get; set; } = false;
            [VRCForgeInput("Optional avatar hierarchy path.", IsRequired = false)] public string avatarPath { get; set; } = "";
            [VRCForgeInput("Asset directory for a newly created FX controller or motion clip.", IsRequired = false)] public string assetDir { get; set; } = "";
            [VRCForgeInput("FX layer name.", IsRequired = false)] public string layerName { get; set; } = "";
            [VRCForgeInput("State name.", IsRequired = false)] public string stateName { get; set; } = "";
            [VRCForgeInput("Destination state name for a transition.", IsRequired = false)] public string destinationStateName { get; set; } = "";
            [VRCForgeInput("Optional exact source state name for a state-to-state transition. Omit to use Any State.", IsRequired = false)] public string sourceStateName { get; set; } = "";
            [VRCForgeInput("Optional explicit animator controller asset path.", IsRequired = false)] public string controllerPath { get; set; } = "";
            [VRCForgeInput("Optional compatibility alias for controllerPath.", IsRequired = false)] public string fxControllerPath { get; set; } = "";
            [VRCForgeInput("Optional new state name.", IsRequired = false)] public string newName { get; set; } = "";
            [VRCForgeInput("Explicit Write Defaults setting. Omit to preserve an existing state or infer the convention for a new state.", IsRequired = false)] public bool? writeDefaults { get; set; }
            [VRCForgeInput("Optional motion AnimationClip asset path.", IsRequired = false)] public string motionClipPath { get; set; } = "";
            [VRCForgeInput("Optional state speed.", IsRequired = false)] public float? speed { get; set; }
            [VRCForgeInput("Expected current state speed; rejects a mismatched or missing state before mutation.", IsRequired = false)] public float? expectedSpeed { get; set; }
            [VRCForgeInput("Optional: use an existing Float parameter as normalized motion time.", IsRequired = false)] public bool? timeParameterActive { get; set; }
            [VRCForgeInput("Optional existing Float Animator parameter used as normalized motion time.", IsRequired = false)] public string timeParameter { get; set; } = "";
            [VRCForgeInput("Optional Any-State transition exit-time flag.", IsRequired = false)] public bool? hasExitTime { get; set; }
            [VRCForgeInput("Optional Any-State transition exit time.", IsRequired = false)] public float? exitTime { get; set; }
            [VRCForgeInput("Optional Any-State transition duration.", IsRequired = false)] public float? duration { get; set; }
            [VRCForgeInput("Optional Any-State self-transition flag.", IsRequired = false)] public bool? canTransitionToSelf { get; set; }
            [VRCForgeInput("Optional transition interruption source: None, Source, Destination, SourceThenDestination, or DestinationThenSource.", IsRequired = false)] public string interruptionSource { get; set; } = "";
            [VRCForgeInput("Optional ordered interruption flag.", IsRequired = false)] public bool? orderedInterruption { get; set; }
            [VRCForgeInput("Optional transition index for deletion.", IsRequired = false)] public int? transitionIndex { get; set; }
            [VRCForgeInput("Optional transition-condition object array.", IsRequired = false)] public object[] conditions { get; set; }
            [VRCForgeInput("Optional single transition condition parameter.", IsRequired = false)] public string parameterName { get; set; } = "";
            [VRCForgeInput("Optional single transition condition mode.", IsRequired = false)] public string conditionMode { get; set; } = "";
            [VRCForgeInput("Optional single transition condition threshold.", IsRequired = false)] public float? threshold { get; set; }
        }

        public static object HandleCommand(JObject @params)
        {
            if (@params?.Property("edits") != null) return UnityFxAnimatorBatch.HandleCommand(@params);
            var recovery = new WriteAnimationCurveTool.AssetEditRecovery();
            var mutationStarted = false;
            var failurePhase = "pre_mutation_validation";
            try
            {
                @params = @params ?? new JObject();
                var action = NormalizeAction(@params["action"]?.ToString() ?? "");
                var preview = @params["preview"]?.Value<bool?>() ?? false;
                var descriptor = AvatarPrimitiveCrudCore.ResolveAvatarDescriptor(@params["avatarPath"]?.ToString() ?? "");
                var assetDir = AvatarPrimitiveCrudCore.NormalizeAssetDir(@params["assetDir"]?.ToString(), descriptor.name, GeneratedAssetPaths.Controllers);
                var animationAssetDir = AvatarPrimitiveCrudCore.NormalizeAssetDir(@params["assetDir"]?.ToString(), descriptor.name, GeneratedAssetPaths.Animations);
                var controller = ResolveAnimatorControllerForPreview(descriptor, @params);
                if (@params["expectedSpeed"] != null
                    && action != "ensure_state" && action != "update_state")
                    throw new InvalidOperationException("State preconditions require ensure_state or update_state.");
                var controllerPath = controller != null ? AssetDatabase.GetAssetPath(controller)
                    : action == "delete_parameter" ? ""
                    : GeneratedAssetPaths.UniqueAssetPath($"{assetDir}/{AvatarPrimitiveCrudCore.Sanitize(descriptor.name, "Avatar")}_FX.controller");
                var motionClipPath = AvatarPrimitiveCrudCore.NormalizeAssetPath(@params["motionClipPath"]?.ToString() ?? "");
                var editsState = action == "ensure_state" || action == "update_state";
                var assignedClip = editsState && !string.IsNullOrEmpty(motionClipPath)
                    ? AssetDatabase.LoadAssetAtPath<AnimationClip>(motionClipPath) : null;
                if (editsState && !string.IsNullOrEmpty(motionClipPath))
                    WriteAnimationCurveTool.ValidateClipBindings(descriptor.gameObject, assignedClip);
                var createsMotionClip = editsState && !string.IsNullOrEmpty(motionClipPath) && assignedClip == null;
                if (createsMotionClip)
                {
                    motionClipPath = GeneratedAssetPaths.ValidateNewAssetPath(motionClipPath);
                    if (AssetDatabase.LoadMainAssetAtPath(motionClipPath) != null
                        || File.Exists(SceneObjectCopyCore.ToAbsoluteAssetPath(motionClipPath)))
                        throw new InvalidOperationException("The motion path is occupied by a non-AnimationClip asset.");
                }
                var plan = new
                {
                    action,
                    avatarPath = AvatarPrimitiveCrudCore.GetTransformPath(descriptor.transform),
                    avatarName = descriptor.name,
                    controllerPath,
                    motionClipPath,
                    assetDir,
                    animationAssetDir,
                    layerName = @params["layerName"]?.ToString() ?? "",
                    stateName = @params["stateName"]?.ToString() ?? "",
                    destinationStateName = @params["destinationStateName"]?.ToString() ?? "",
                    sourceStateName = @params["sourceStateName"]?.ToString() ?? "",
                    timeParameterActive = @params["timeParameterActive"]?.Value<bool?>(),
                    timeParameter = @params["timeParameter"]?.ToString() ?? "",
                    transitionScope = string.IsNullOrWhiteSpace(@params["sourceStateName"]?.ToString())
                        ? "AnyState"
                        : $"{@params["sourceStateName"]}->{(@params["destinationStateName"]?.ToString() ?? @params["stateName"]?.ToString() ?? "")}",
                    parameterName = @params["parameterName"]?.ToString() ?? ""
                };
                if (action == "delete_parameter")
                {
                    return HandleDeleteParameter(controller, @params, preview, plan);
                }
                ValidateEdit(controller, action, @params);
                JObject stateChange = null;
                if (editsState)
                {
                    var layer = controller?.layers.SingleOrDefault(item => item.name == plan.layerName.Trim());
                    var existing = AvatarPrimitiveCrudCore.FindState(layer?.stateMachine, plan.stateName.Trim());
                    var avatar = controller == null || AnimatorWriteDefaults.IsAvatarFxController(descriptor, controller) ? descriptor : null;
                    var writeDefaults = AnimatorWriteDefaults.Resolve(controller, layer, @params["writeDefaults"]?.Value<bool?>(), existing, avatar);
                    var assignsMotion = @params["motionClipPath"] != null;
                    if ((existing == null || assignsMotion || existing.writeDefaultValues != writeDefaults) && !createsMotionClip)
                        AnimatorWriteDefaults.RequireUsableMotion(plan.stateName, writeDefaults,
                            !writeDefaults && AnimatorWriteDefaults.HasEmptyMotion(assignsMotion ? assignedClip : existing?.motion));
                    if (existing == null && @params["writeDefaults"] == null)
                    {
                        @params = (JObject)@params.DeepClone();
                        @params["writeDefaults"] = writeDefaults;
                    }
                    if (existing != null && @params["expectedSpeed"] != null)
                    {
                        var expSpeed = @params["expectedSpeed"].Value<float>();
                        if (Math.Abs(existing.speed - expSpeed) > 0.0001f)
                            return VRCForgeToolResult.TargetChanged("FX state speed changed before execution.", failurePhase);
                    }
                    stateChange = BuildStateChange(existing, @params);
                }
                if (preview)
                {
                    if (action == "ensure_transition" || action == "delete_transition")
                    {
                        ValidateTransitionPreview(controller, @params);
                    }
                    return VRCForgeToolResult.Completed($"Preview: would manage FX animator ({action}).", new {
                        ok = true, preview = true, plan, stateChange,
                        mutationStarted = false, committed = false });
                }

                var createdController = controller == null;
                recovery.Capture(controllerPath);
                if (createsMotionClip) recovery.Capture(motionClipPath);
                recovery.Begin();
                if (createdController) Undo.RegisterCompleteObjectUndo(descriptor, "VRCForge: Assign FX Controller");
                mutationStarted = true;
                failurePhase = "unity_mutation";
                controller = AvatarPrimitiveCrudCore.ResolveAnimatorController(descriptor, @params, assetDir, controllerPath);
                Undo.RegisterCompleteObjectUndo(controller, "VRCForge: Manage FX Animator");
                Apply(action, controller, @params, animationAssetDir);
                var expected = DescribeController(controller);
                EditorUtility.SetDirty(controller);
                failurePhase = "asset_save";
                AssetDatabase.SaveAssetIfDirty(controller);
                if (createsMotionClip)
                {
                    var motion = AssetDatabase.LoadAssetAtPath<AnimationClip>(motionClipPath);
                    if (motion != null) AssetDatabase.SaveAssetIfDirty(motion);
                }
                if (EditorUtility.IsDirty(controller)) throw new InvalidOperationException("FX controller remained dirty after save.");
                if (createdController)
                {
                    Undo.FlushUndoRecordObjects();
                    UnityEditor.SceneManagement.EditorSceneManager.MarkSceneDirty(descriptor.gameObject.scene);
                }
                failurePhase = "persisted_readback";
                AssetDatabase.ImportAsset(controllerPath, ImportAssetOptions.ForceSynchronousImport | ImportAssetOptions.ForceUpdate);
                var readbackController = AssetDatabase.LoadAssetAtPath<AnimatorController>(controllerPath)
                    ?? throw new InvalidOperationException("FX controller persisted readback failed.");
                var actual = DescribeController(readbackController);
                if (!JToken.DeepEquals(expected, actual))
                    throw new InvalidOperationException("FX controller persisted state/transition/parameter readback differs from the applied plan.");
                if (createdController && AvatarPrimitiveCrudCore.GetFxController(descriptor) != readbackController)
                    throw new InvalidOperationException("Avatar FX controller assignment readback failed.");
                var evidence = SceneObjectCopyCore.ReadStableAssetEvidence(controllerPath, "FX authoring readback");
                recovery.Complete();
                var fxMessage = createdController
                    ? $"FX animator action '{action}' completed（{SceneObjectCopyCore.SceneNotSavedNotice}）."
                    : $"FX animator action '{action}' completed.";
                return VRCForgeToolResult.Completed(fxMessage, new
                {
                    schema = "vrcforge.fx_animator_write.v1",
                    verified = true,
                    sceneSaved = false,
                    inMemoryReadback = createdController,
                    readbackVerified = true,
                    persistedReadback = !createdController,
                    persistenceState = createdController ? "in_memory" : "persisted",
                    sceneSaveNotice = createdController ? SceneObjectCopyCore.SceneNotSavedNotice : string.Empty,
                    mutationStarted = true, mutationApplied = true, committed = true, commitState = "committed",
                    checkpointRecoveryRequired = false, temporaryCleanupRequired = false,
                    readback = new { persisted = !createdController, inMemory = createdController, controllerPath, assetGuid = evidence.Guid,
                        fileDigest = evidence.File.Digest, state = UnityFxAnimatorBatch.Projection(actual) },
                    ok = true,
                    preview = false,
                    action,
                    controllerPath = AssetDatabase.GetAssetPath(readbackController),
                    layerCount = readbackController.layers.Length
                });
            }
            catch (Exception ex)
            {
                return WriteAnimationCurveTool.EditFailure("fx_animator_rejected", ex, mutationStarted, failurePhase, recovery);
            }
        }

        internal static void ApplyForBatch(string action, AnimatorController controller, JObject arguments) => Apply(action, controller, arguments, "");
        internal static JToken DescribeForBatch(AnimatorController controller) => DescribeController(controller);

        private static void ValidateEdit(AnimatorController controller, string action, JObject arguments)
        {
            var layerName = Required(arguments, "layerName");
            var matchingLayers = controller?.layers.Where(item => item.name == layerName).ToArray()
                ?? Array.Empty<AnimatorControllerLayer>();
            if (matchingLayers.Length > 1)
                throw new InvalidOperationException($"Layer name '{layerName}' is ambiguous within the FX controller.");
            var layer = matchingLayers.FirstOrDefault();
            if (layer != null)
            {
                if (action == "ensure_state" || action == "update_state" || action == "delete_state")
                    ValidateStateNameIdentity(layer.stateMachine, Required(arguments, "stateName"));
                if (action == "ensure_transition" || action == "delete_transition")
                {
                    ValidateStateNameIdentity(layer.stateMachine, (arguments["sourceStateName"]?.ToString() ?? "").Trim());
                    ValidateStateNameIdentity(layer.stateMachine,
                        (arguments["destinationStateName"]?.ToString() ?? arguments["stateName"]?.ToString() ?? "").Trim());
                }
            }
            if (action == "ensure_transition" || action == "delete_transition")
            {
                ValidateTransitionPreview(controller, arguments);
                foreach (var key in new[] { "duration", "exitTime" })
                    if (arguments[key] != null)
                    {
                        var number = arguments[key].Value<float>();
                        WriteAnimationCurveTool.RequireFinite(number, key);
                        if (number < 0) throw new InvalidOperationException(key + " cannot be negative.");
                    }
                if (arguments["hasExitTime"] != null) arguments["hasExitTime"].Value<bool>();
                if (arguments["canTransitionToSelf"] != null) arguments["canTransitionToSelf"].Value<bool>();
                if (arguments["interruptionSource"] != null) ParseInterruptionSource(arguments["interruptionSource"].ToString());
                if (arguments["orderedInterruption"] != null) arguments["orderedInterruption"].Value<bool>();
            }
            if (action == "ensure_state" || action == "update_state" || action == "delete_state")
            {
                Required(arguments, "stateName");
                if (arguments["newName"] != null) Required(arguments, "newName");
                if (arguments["speed"] != null) WriteAnimationCurveTool.RequireFinite(arguments["speed"].Value<float>(), "speed");
                if (arguments["writeDefaults"] != null) arguments["writeDefaults"].Value<bool>();
                var existingTimeParameter = "";
                if (action == "ensure_state" || action == "update_state")
                {
                    var existingLayer = controller?.layers.FirstOrDefault(item => item.name == arguments["layerName"]?.ToString());
                    var existing = existingLayer == null ? null : AvatarPrimitiveCrudCore.FindState(existingLayer.stateMachine, arguments["stateName"]?.ToString() ?? "");
                    if (action == "update_state" && existing == null)
                        throw new InvalidOperationException("State not found for update; ensure_state is required to create a state.");
                    existingTimeParameter = existing?.timeParameter ?? "";
                }
                ValidateTimeParameter(controller, arguments, existingTimeParameter);
            }
            if (action == "delete_layer" || action == "delete_state")
            {
                if (controller == null) throw new InvalidOperationException("AnimatorController not found.");
                var deletionLayer = FindLayer(controller, layerName);
                if (action == "delete_state" && AvatarPrimitiveCrudCore.FindState(deletionLayer.stateMachine, Required(arguments, "stateName")) == null)
                    throw new InvalidOperationException("State not found.");
            }
        }

        private static void ValidateStateNameIdentity(AnimatorStateMachine root, string stateName)
        {
            if (root == null || string.IsNullOrWhiteSpace(stateName)) return;
            var pending = new Stack<AnimatorStateMachine>();
            pending.Push(root);
            var matches = 0;
            while (pending.Count > 0)
            {
                var machine = pending.Pop();
                foreach (var child in machine.states)
                    if (child.state != null && string.Equals(child.state.name, stateName, StringComparison.Ordinal) && ++matches > 1)
                        throw new InvalidOperationException($"State name '{stateName}' is ambiguous within the FX layer.");
                foreach (var child in machine.stateMachines)
                    if (child.stateMachine != null) pending.Push(child.stateMachine);
            }
        }

        internal static JObject BuildStateChange(AnimatorState state, JObject arguments)
        {
            if (arguments["expectedSpeed"] != null && (state == null || state.speed != arguments["expectedSpeed"].Value<float>()))
                throw new InvalidOperationException("FX state speed differs from expectedSpeed; inspect the current preview before writing.");
            var before = state == null ? null : new JObject {
                ["name"] = state.name, ["speed"] = state.speed, ["writeDefaultValues"] = state.writeDefaultValues,
                ["timeParameterActive"] = state.timeParameterActive, ["timeParameter"] = state.timeParameter ?? "",
                ["motionPath"] = AssetDatabase.GetAssetPath(state.motion) };
            var after = before == null ? new JObject {
                ["name"] = arguments["stateName"]?.ToString() ?? "", ["speed"] = 1f,
                ["writeDefaultValues"] = arguments["writeDefaults"].Value<bool>(), ["timeParameterActive"] = false,
                ["timeParameter"] = "", ["motionPath"] = "" }
                : (JObject)before.DeepClone();
            if (arguments["newName"] != null) after["name"] = arguments["newName"].ToString().Trim();
            if (arguments["speed"] != null) after["speed"] = arguments["speed"].Value<float>();
            if (arguments["writeDefaults"] != null) after["writeDefaultValues"] = arguments["writeDefaults"].Value<bool>();
            if (arguments["timeParameterActive"] != null) after["timeParameterActive"] = arguments["timeParameterActive"].Value<bool>();
            if (arguments["timeParameter"] != null) after["timeParameter"] = arguments["timeParameter"].ToString().Trim();
            if (arguments["motionClipPath"] != null) after["motionPath"] = AvatarPrimitiveCrudCore.NormalizeAssetPath(arguments["motionClipPath"].ToString());
            return new JObject { ["before"] = before == null ? JValue.CreateNull() : (JToken)before, ["after"] = after };
        }

        private static string ControllerStateDigest(AnimatorController controller)
        {
            var path = controller == null ? "" : AssetDatabase.GetAssetPath(controller);
            var text = path + "\n" + AssetDatabase.AssetPathToGUID(path) + "\n"
                + (controller == null ? "null" : DescribeController(controller).ToString(Newtonsoft.Json.Formatting.None));
            using (var sha = System.Security.Cryptography.SHA256.Create())
                return BitConverter.ToString(sha.ComputeHash(System.Text.Encoding.UTF8.GetBytes(text))).Replace("-", "").ToLowerInvariant();
        }

        private static JToken DescribeController(AnimatorController controller)
        {
            return JToken.FromObject(new
            {
                parameters = (controller.parameters ?? Array.Empty<AnimatorControllerParameter>()).Select(parameter => new
                { parameter.name, type = parameter.type.ToString(), parameter.defaultBool, parameter.defaultFloat, parameter.defaultInt }).ToArray(),
                layers = controller.layers.Select(layer => new
                { layer.name, layer.defaultWeight, mode = layer.blendingMode.ToString(),
                    maskPath = AssetDatabase.GetAssetPath(layer.avatarMask), machine = DescribeMachine(layer.stateMachine) }).ToArray()
            });
        }

        private static object DescribeMachine(AnimatorStateMachine machine)
        {
            if (machine == null) return null;
            return new
            {
                machine.name, defaultState = machine.defaultState != null ? machine.defaultState.name : "",
                anyStateTransitions = (machine.anyStateTransitions ?? Array.Empty<AnimatorStateTransition>()).Select(DescribeTransition).ToArray(),
                states = machine.states.Select(child => new
                {
                    child.state.name, child.state.speed, child.state.writeDefaultValues,
                    child.state.timeParameterActive, child.state.timeParameter,
                    motionPath = AssetDatabase.GetAssetPath(child.state.motion),
                    _directBlendTree = AnimatorWriteDefaults.IsDirectBlendTree(child.state),
                    _emptyMotion = AnimatorWriteDefaults.HasEmptyMotion(child.state.motion),
                    transitions = (child.state.transitions ?? Array.Empty<AnimatorStateTransition>()).Select(DescribeTransition).ToArray()
                }).ToArray(),
                machines = machine.stateMachines.Select(child => DescribeMachine(child.stateMachine)).ToArray()
            };
        }

        private static object DescribeTransition(AnimatorStateTransition transition)
        {
            if (transition == null) return null;
            return new
            {
                destination = transition.destinationState != null ? transition.destinationState.name : "",
                transition.isExit, transition.hasExitTime, transition.exitTime, transition.duration,
                transition.hasFixedDuration, transition.canTransitionToSelf,
                interruptionSource = FormatInterruptionSource(transition.interruptionSource),
                transition.orderedInterruption,
                conditions = transition.conditions.Select(condition => new
                { condition.parameter, mode = condition.mode.ToString(), condition.threshold }).ToArray()
            };
        }

        private static object HandleDeleteParameter(
            AnimatorController controller,
            JObject @params,
            bool preview,
            object plan)
        {
            var parameterName = string.Empty;
            var controllerPath = string.Empty;
            var absolutePath = string.Empty;
            byte[] beforeBytes = null;
            StableAssetEvidence beforeEvidence = null;
            var undoGroup = -1;
            var mutationStarted = false;
            var mutationApplied = false;
            var failurePhase = "pre_mutation_validation";
            try
            {
                parameterName = Required(@params, "parameterName");
                var parameterIndex = ValidateUnusedParameterDeletion(controller, parameterName);
                var beforeParameterCount = (controller.parameters ?? Array.Empty<AnimatorControllerParameter>()).Length;
                if (preview)
                {
                    return VRCForgeToolResult.Completed(
                        "Preview: would delete one unused FX animator parameter.",
                        new
                        {
                            ok = true,
                            preview = true,
                            plan,
                            parameterName,
                            parameterIndex,
                            beforeParameterCount,
                            mutationStarted = false,
                            committed = false,
                            commitState = "not_started"
                        });
                }

                controllerPath = AvatarPrimitiveCrudCore.NormalizeAssetPath(AssetDatabase.GetAssetPath(controller));
                if (string.IsNullOrWhiteSpace(controllerPath) || !controllerPath.StartsWith("Assets/", StringComparison.Ordinal))
                {
                    throw new InvalidOperationException("FX AnimatorController must be a persistent Assets asset.");
                }
                beforeEvidence = SceneObjectCopyCore.ReadStableAssetEvidence(
                    controllerPath,
                    "FX animator parameter deletion pre-state");
                absolutePath = SceneObjectCopyCore.ToAbsoluteAssetPath(controllerPath);
                var fileInfo = new FileInfo(absolutePath);
                if (!fileInfo.Exists || fileInfo.Length <= 0 || fileInfo.Length > MaxAnimatorControllerBackupBytes)
                {
                    throw new InvalidOperationException("FX AnimatorController exceeds the bounded rollback size.");
                }
                beforeBytes = File.ReadAllBytes(absolutePath);

                Undo.IncrementCurrentGroup();
                undoGroup = Undo.GetCurrentGroup();
                Undo.SetCurrentGroupName("Delete unused FX animator parameter");
                Undo.RegisterCompleteObjectUndo(controller, "Delete unused FX animator parameter");
                mutationStarted = true;
                failurePhase = "unity_mutation";
                controller.RemoveParameter(parameterIndex);
                mutationApplied = true;
                EditorUtility.SetDirty(controller);

                failurePhase = "asset_save";
                AssetDatabase.SaveAssetIfDirty(controller);
                if (EditorUtility.IsDirty(controller))
                {
                    throw new InvalidOperationException("FX AnimatorController remained dirty after save.");
                }

                failurePhase = "persisted_readback";
                AssetDatabase.ImportAsset(controllerPath, ImportAssetOptions.ForceSynchronousImport | ImportAssetOptions.ForceUpdate);
                var afterEvidence = SceneObjectCopyCore.ReadStableAssetEvidence(
                    controllerPath,
                    "FX animator parameter deletion readback");
                var readback = AssetDatabase.LoadAssetAtPath<AnimatorController>(controllerPath);
                var afterParameters = readback != null
                    ? readback.parameters ?? Array.Empty<AnimatorControllerParameter>()
                    : Array.Empty<AnimatorControllerParameter>();
                if (readback == null
                    || afterParameters.Any(item => item != null && item.name == parameterName)
                    || afterParameters.Length != beforeParameterCount - 1
                    || string.Equals(afterEvidence.File.Digest, beforeEvidence.File.Digest, StringComparison.OrdinalIgnoreCase))
                {
                    throw new InvalidOperationException("FX animator parameter deletion persisted readback was not exact.");
                }
                Undo.CollapseUndoOperations(undoGroup);
                return VRCForgeToolResult.Completed(
                    "Unused FX animator parameter deleted and verified.",
                    new
                    {
                        ok = true,
                        preview = false,
                        action = "delete_parameter",
                        schema = "vrcforge.fx_animator_write.v1", verified = true, persistedReadback = true,
                        readback = new { persisted = true, controllerPath, parameterName,
                            parameterAbsent = true, fileDigest = afterEvidence.File.Digest },
                        controllerPath,
                        parameterName,
                        beforeParameterCount,
                        afterParameterCount = afterParameters.Length,
                        fileDigestBefore = beforeEvidence.File.Digest,
                        fileDigestAfter = afterEvidence.File.Digest,
                        mutationStarted = true,
                        committed = true,
                        commitState = "committed",
                        checkpointRecoveryRequired = false,
                        temporaryCleanupRequired = false
                    });
            }
            catch (Exception ex)
            {
                if (!mutationStarted)
                {
                    return VRCForgeToolResult.RejectedBeforeMutation("fx_animator_delete_parameter_rejected",
                        ex.Message,
                        "unity_core_tool",
                        failurePhase,
                        false,
                        new { action = "delete_parameter", controllerPath, parameterName, exceptionType = ex.GetType().FullName },
                        exception: ex);
                }

                var restored = RestoreAnimatorControllerPreState(
                    controllerPath,
                    absolutePath,
                    beforeBytes,
                    beforeEvidence,
                    parameterName,
                    undoGroup);
                return VRCForgeToolResult.FailedWithException("fx_animator_delete_parameter_failed_after_mutation",
                    ex.Message,
                    ex,
                    new
                    {
                        failureLayer = "unity_core_tool",
                        failurePhase,
                        toolRoutingStarted = true,
                        mutationStarted = true,
                        mutationApplied,
                        committed = false,
                        commitState = restored ? "rolled_back" : "unknown",
                        commitStateKnown = restored,
                        retryable = false,
                        checkpointRecoveryRequired = !restored,
                        temporaryCleanupRequired = false,
                        restored,
                        action = "delete_parameter",
                        controllerPath,
                        parameterName,
                        exceptionType = ex.GetType().FullName
                    });
            }
        }

        private static int ValidateUnusedParameterDeletion(
            AnimatorController controller,
            string parameterName)
        {
            var parameters = controller.parameters ?? Array.Empty<AnimatorControllerParameter>();
            var parameterIndex = Array.FindIndex(parameters, item => item != null && item.name == parameterName);
            if (parameterIndex < 0)
            {
                throw new InvalidOperationException($"Animator parameter not found: {parameterName}");
            }
            var references = new List<string>();
            foreach (var layer in controller.layers ?? Array.Empty<AnimatorControllerLayer>())
            {
                CollectParameterReferences(layer.stateMachine, layer.name, parameterName, references);
            }
            if (references.Count > 0)
            {
                throw new InvalidOperationException(
                    $"Animator parameter '{parameterName}' is still referenced by: {string.Join(", ", references.Distinct())}");
            }
            return parameterIndex;
        }

        private static bool RestoreAnimatorControllerPreState(
            string controllerPath,
            string absolutePath,
            byte[] beforeBytes,
            StableAssetEvidence beforeEvidence,
            string parameterName,
            int undoGroup)
        {
            try
            {
                Undo.RevertAllDownToGroup(undoGroup);
            }
            catch
            {
                // Exact file restoration below is authoritative.
            }
            if (string.IsNullOrWhiteSpace(controllerPath)
                || string.IsNullOrWhiteSpace(absolutePath)
                || beforeBytes == null
                || beforeEvidence == null)
            {
                return false;
            }

            var tempPath = absolutePath + ".vrcforge-restore-" + Guid.NewGuid().ToString("N") + ".tmp";
            try
            {
                File.WriteAllBytes(tempPath, beforeBytes);
                File.Replace(tempPath, absolutePath, null);
                AssetDatabase.ImportAsset(
                    controllerPath,
                    ImportAssetOptions.ForceSynchronousImport | ImportAssetOptions.ForceUpdate);
                var restoredEvidence = SceneObjectCopyCore.ReadStableAssetEvidence(
                    controllerPath,
                    "FX animator parameter deletion compensation");
                var restored = AssetDatabase.LoadAssetAtPath<AnimatorController>(controllerPath);
                return restored != null
                    && (restored.parameters ?? Array.Empty<AnimatorControllerParameter>())
                        .Any(item => item != null && item.name == parameterName)
                    && string.Equals(
                        restoredEvidence.File.Digest,
                        beforeEvidence.File.Digest,
                        StringComparison.OrdinalIgnoreCase)
                    && File.ReadAllBytes(absolutePath).SequenceEqual(beforeBytes);
            }
            catch
            {
                return false;
            }
            finally
            {
                try
                {
                    if (File.Exists(tempPath))
                    {
                        File.Delete(tempPath);
                    }
                }
                catch
                {
                    // Cleanup status remains unknown through the returned failure object.
                }
            }
        }

        private static string NormalizeAction(string value)
        {
            var action = (value ?? "").Trim().ToLowerInvariant().Replace("-", "_");
            if (action == "add_layer") return "ensure_layer";
            if (action == "add_state") return "ensure_state";
            if (action == "set_state" || action == "edit_state") return "update_state";
            if (action == "add_transition") return "ensure_transition";
            if (action == "remove_layer") return "delete_layer";
            if (action == "remove_state") return "delete_state";
            if (action == "remove_transition") return "delete_transition";
            if (action == "remove_parameter") return "delete_parameter";
            if (!new[] { "ensure_layer", "delete_layer", "ensure_state", "update_state", "delete_state", "ensure_transition", "delete_transition", "delete_parameter" }.Contains(action))
            {
                throw new InvalidOperationException("action must be one of: ensure_layer, delete_layer, ensure_state, update_state, delete_state, ensure_transition, delete_transition, delete_parameter.");
            }
            return action;
        }

        private static AnimatorController ResolveAnimatorControllerForPreview(VRCAvatarDescriptor descriptor, JObject @params)
        {
            var explicitPath = AvatarPrimitiveCrudCore.NormalizeAssetPath(@params?["controllerPath"]?.ToString() ?? @params?["fxControllerPath"]?.ToString() ?? "");
            if (!string.IsNullOrWhiteSpace(explicitPath))
            {
                var explicitController = AssetDatabase.LoadAssetAtPath<AnimatorController>(explicitPath);
                if (explicitController == null)
                {
                    throw new InvalidOperationException($"AnimatorController not found: {explicitPath}");
                }
                return explicitController;
            }
            return AvatarPrimitiveCrudCore.GetFxController(descriptor);
        }

        private static void Apply(string action, AnimatorController controller, JObject @params, string assetDir)
        {
            if (action == "ensure_layer")
            {
                EnsureLayer(controller, Required(@params, "layerName"));
            }
            else if (action == "delete_layer")
            {
                DeleteLayer(controller, Required(@params, "layerName"));
            }
            else if (action == "ensure_state" || action == "update_state")
            {
                var layer = EnsureLayer(controller, Required(@params, "layerName"));
                var stateName = Required(@params, "stateName");
                var state = AvatarPrimitiveCrudCore.FindState(layer.stateMachine, stateName);
                if (state == null)
                {
                    state = layer.stateMachine.AddState(stateName);
                }
                UpdateState(state, @params, assetDir);
            }
            else if (action == "delete_state")
            {
                var layer = FindLayer(controller, Required(@params, "layerName"));
                var stateName = Required(@params, "stateName");
                var machine = AvatarPrimitiveCrudCore.FindStateMachineForState(layer.stateMachine, stateName)
                    ?? throw new InvalidOperationException($"State not found: {stateName}");
                var child = machine.states.First(item => item.state != null && item.state.name == stateName);
                machine.RemoveState(child.state);
            }
            else if (action == "ensure_transition")
            {
                EnsureTransition(controller, @params);
            }
            else if (action == "delete_transition")
            {
                DeleteTransition(controller, @params);
            }
            else if (action == "delete_parameter")
            {
                DeleteUnusedParameter(controller, Required(@params, "parameterName"));
            }
        }

        private static void DeleteUnusedParameter(AnimatorController controller, string parameterName)
        {
            var parameterIndex = ValidateUnusedParameterDeletion(controller, parameterName);
            controller.RemoveParameter(parameterIndex);
        }

        private static void CollectParameterReferences(
            AnimatorStateMachine machine,
            string scope,
            string parameterName,
            List<string> references
        )
        {
            if (machine == null)
            {
                return;
            }
            CollectTransitionReferences(machine.anyStateTransitions, scope + "/AnyState", parameterName, references);
            CollectTransitionReferences(machine.entryTransitions, scope + "/Entry", parameterName, references);
            CollectBehaviourReferences(machine.behaviours, scope + "/StateMachine", parameterName, references);

            foreach (var child in machine.states)
            {
                var state = child.state;
                if (state == null)
                {
                    continue;
                }
                var stateScope = scope + "/" + state.name;
                CollectTransitionReferences(state.transitions, stateScope, parameterName, references);
                CollectBehaviourReferences(state.behaviours, stateScope, parameterName, references);
                if ((state.speedParameterActive && state.speedParameter == parameterName)
                    || (state.mirrorParameterActive && state.mirrorParameter == parameterName)
                    || (state.cycleOffsetParameterActive && state.cycleOffsetParameter == parameterName)
                    || (state.timeParameterActive && state.timeParameter == parameterName))
                {
                    references.Add(stateScope + "/StateParameter");
                }
                CollectMotionReferences(state.motion, stateScope, parameterName, references);
            }

            foreach (var child in machine.stateMachines)
            {
                if (child.stateMachine != null)
                {
                    CollectParameterReferences(child.stateMachine, scope + "/" + child.stateMachine.name, parameterName, references);
                }
            }
        }

        private static void CollectTransitionReferences(
            IEnumerable<AnimatorTransitionBase> transitions,
            string scope,
            string parameterName,
            List<string> references
        )
        {
            foreach (var transition in transitions ?? Enumerable.Empty<AnimatorTransitionBase>())
            {
                if (transition != null && transition.conditions.Any(item => item.parameter == parameterName))
                {
                    references.Add(scope + "/Transition");
                }
            }
        }

        private static void CollectMotionReferences(
            Motion motion,
            string scope,
            string parameterName,
            List<string> references
        )
        {
            var blendTree = motion as BlendTree;
            if (blendTree == null)
            {
                return;
            }
            if (blendTree.blendParameter == parameterName || blendTree.blendParameterY == parameterName)
            {
                references.Add(scope + "/BlendTree");
            }
            foreach (var child in blendTree.children)
            {
                if (child.directBlendParameter == parameterName)
                {
                    references.Add(scope + "/BlendTreeDirect");
                }
                CollectMotionReferences(child.motion, scope + "/BlendTreeChild", parameterName, references);
            }
        }

        private static void CollectBehaviourReferences(
            IEnumerable<StateMachineBehaviour> behaviours,
            string scope,
            string parameterName,
            List<string> references
        )
        {
            foreach (var behaviour in behaviours ?? Enumerable.Empty<StateMachineBehaviour>())
            {
                if (behaviour == null)
                {
                    continue;
                }
                var serialized = new SerializedObject(behaviour);
                var property = serialized.GetIterator();
                var enterChildren = true;
                while (property.NextVisible(enterChildren))
                {
                    enterChildren = false;
                    if (property.propertyType == SerializedPropertyType.String
                        && property.propertyPath != "m_Name"
                        && property.stringValue == parameterName)
                    {
                        references.Add(scope + "/" + behaviour.GetType().Name + ":" + property.propertyPath);
                    }
                }
            }
        }

        private static AnimatorControllerLayer EnsureLayer(AnimatorController controller, string layerName)
        {
            var existing = controller.layers.FirstOrDefault(layer => layer.name == layerName);
            if (existing != null)
            {
                return existing;
            }
            controller.AddLayer(layerName);
            var all = controller.layers;
            var created = all[all.Length - 1];
            created.defaultWeight = 1f;
            all[all.Length - 1] = created;
            controller.layers = all;
            return created;
        }

        private static AnimatorControllerLayer FindLayer(AnimatorController controller, string layerName)
        {
            return controller.layers.FirstOrDefault(layer => layer.name == layerName)
                ?? throw new InvalidOperationException($"FX layer not found: {layerName}");
        }

        private static void DeleteLayer(AnimatorController controller, string layerName)
        {
            var layers = controller.layers.ToList();
            var index = layers.FindIndex(layer => layer.name == layerName);
            if (index < 0)
            {
                throw new InvalidOperationException($"FX layer not found: {layerName}");
            }
            layers.RemoveAt(index);
            controller.layers = layers.ToArray();
        }

        private static void UpdateState(AnimatorState state, JObject @params, string assetDir)
        {
            if (@params["newName"] != null)
            {
                state.name = @params["newName"].ToString().Trim();
            }
            if (@params["writeDefaults"] != null)
            {
                state.writeDefaultValues = @params["writeDefaults"].Value<bool>();
            }
            if (@params["motionClipPath"] != null)
            {
                state.motion = LoadOrCreateClip(@params["motionClipPath"].ToString(), assetDir, state.writeDefaultValues);
            }
            if (@params["speed"] != null)
            {
                state.speed = @params["speed"].Value<float>();
            }
            if (@params["timeParameter"] != null)
            {
                state.timeParameter = @params["timeParameter"].ToString().Trim();
            }
            if (@params["timeParameterActive"] != null)
            {
                state.timeParameterActive = @params["timeParameterActive"].Value<bool>();
            }
        }

        internal static void ValidateTimeParameter(AnimatorController controller, JObject arguments, string existingTimeParameter = "")
        {
            if (arguments["timeParameterActive"] == null && arguments["timeParameter"] == null) return;
            if (arguments["timeParameterActive"] != null && arguments["timeParameterActive"].Type != JTokenType.Boolean)
                throw new InvalidOperationException("timeParameterActive must be boolean.");
            var requested = arguments["timeParameter"] != null
                ? arguments["timeParameter"].ToString().Trim()
                : (existingTimeParameter ?? "").Trim();
            if (arguments["timeParameter"] != null && requested.Length == 0)
                throw new InvalidOperationException("timeParameter must be non-empty when provided.");
            var active = arguments["timeParameterActive"]?.Value<bool>() ?? false;
            if (active && requested.Length == 0)
                throw new InvalidOperationException("timeParameter is required when timeParameterActive is true.");
            if (!active && requested.Length == 0) return;
            var parameter = controller?.parameters?.SingleOrDefault(item => item.name == requested);
            if (parameter == null || parameter.type != AnimatorControllerParameterType.Float)
                throw new InvalidOperationException("timeParameter must reference an existing Float Animator parameter.");
        }

        private static AnimationClip LoadOrCreateClip(string rawPath, string assetDir, bool writeDefaults)
        {
            var path = AvatarPrimitiveCrudCore.NormalizeAssetPath(rawPath);
            if (string.IsNullOrWhiteSpace(path))
            {
                return null;
            }
            var clip = AssetDatabase.LoadAssetAtPath<AnimationClip>(path);
            if (clip != null)
            {
                return clip;
            }
            path = GeneratedAssetPaths.ValidateNewAssetPath(path);
            var folder = Path.GetDirectoryName(path)?.Replace("\\", "/") ?? assetDir;
            AvatarPrimitiveCrudCore.EnsureAssetFolder(folder);
            clip = new AnimationClip { name = Path.GetFileNameWithoutExtension(path) };
            if (!writeDefaults)
            {
                AnimatorWriteDefaults.AddTimingCurve(clip);
                AnimatorWriteDefaults.RequireUsableMotion(clip.name, writeDefaults, clip.empty);
            }
            AssetDatabase.CreateAsset(clip, path);
            Undo.RegisterCreatedObjectUndo(clip, "Create state motion clip");
            return clip;
        }

        private static void EnsureTransition(AnimatorController controller, JObject @params)
        {
            var layer = FindLayer(controller, Required(@params, "layerName"));
            var destinationName = Required(@params, "destinationStateName", "stateName");
            var destination = AvatarPrimitiveCrudCore.FindState(layer.stateMachine, destinationName)
                ?? throw new InvalidOperationException($"Destination state not found: {destinationName}");
            var sourceName = (@params["sourceStateName"]?.ToString() ?? "").Trim();
            var transition = string.IsNullOrWhiteSpace(sourceName)
                ? layer.stateMachine.AddAnyStateTransition(destination)
                : (AvatarPrimitiveCrudCore.FindState(layer.stateMachine, sourceName)
                    ?? throw new InvalidOperationException($"Source state not found: {sourceName}")).AddTransition(destination);
            transition.hasExitTime = @params["hasExitTime"]?.Value<bool?>() ?? false;
            transition.exitTime = @params["exitTime"]?.Value<float?>() ?? 0f;
            transition.duration = @params["duration"]?.Value<float?>() ?? 0f;
            transition.canTransitionToSelf = @params["canTransitionToSelf"]?.Value<bool?>() ?? false;
            if (@params["interruptionSource"] != null)
            {
                transition.interruptionSource = ParseInterruptionSource(@params["interruptionSource"].ToString());
            }
            if (@params["orderedInterruption"] != null)
            {
                transition.orderedInterruption = @params["orderedInterruption"].Value<bool>();
            }
            foreach (var condition in ReadConditions(@params))
            {
                transition.AddCondition(condition.mode, condition.threshold, condition.parameter);
            }
        }

        private static TransitionInterruptionSource ParseInterruptionSource(string value)
        {
            switch (value)
            {
                case "None": return TransitionInterruptionSource.None;
                case "Source": return TransitionInterruptionSource.Source;
                case "Destination": return TransitionInterruptionSource.Destination;
                case "SourceThenDestination": return TransitionInterruptionSource.SourceThenDestination;
                case "DestinationThenSource": return TransitionInterruptionSource.DestinationThenSource;
                default: throw new InvalidOperationException("interruptionSource must be None, Source, Destination, SourceThenDestination, or DestinationThenSource.");
            }
        }

        private static string FormatInterruptionSource(TransitionInterruptionSource value)
        {
            switch (value)
            {
                case TransitionInterruptionSource.Source: return "Source";
                case TransitionInterruptionSource.Destination: return "Destination";
                case TransitionInterruptionSource.SourceThenDestination: return "SourceThenDestination";
                case TransitionInterruptionSource.DestinationThenSource: return "DestinationThenSource";
                default: return "None";
            }
        }

        private static void DeleteTransition(AnimatorController controller, JObject @params)
        {
            var layer = FindLayer(controller, Required(@params, "layerName"));
            var sourceName = (@params["sourceStateName"]?.ToString() ?? "").Trim();
            if (!string.IsNullOrWhiteSpace(sourceName))
            {
                var source = AvatarPrimitiveCrudCore.FindState(layer.stateMachine, sourceName)
                    ?? throw new InvalidOperationException($"Source state not found: {sourceName}");
                var destinationName = @params["destinationStateName"]?.ToString() ?? @params["stateName"]?.ToString() ?? "";
                var transitions = source.transitions ?? Array.Empty<AnimatorStateTransition>();
                var directedIndex = @params["transitionIndex"]?.Value<int?>() ?? -1;
                if (directedIndex < 0)
                {
                    if (transitions.Count(item => item != null && item.destinationState != null
                        && item.destinationState.name == destinationName) > 1)
                        throw new InvalidOperationException("Transition destination is ambiguous; pass transitionIndex.");
                    directedIndex = Array.FindIndex(transitions, item => item != null && item.destinationState != null
                        && item.destinationState.name == destinationName);
                }
                if (directedIndex < 0 || directedIndex >= transitions.Length)
                {
                    throw new InvalidOperationException($"State-to-state transition not found: {sourceName} -> {destinationName}. Pass transitionIndex or destinationStateName.");
                }
                if (!string.IsNullOrWhiteSpace(destinationName)
                    && (transitions[directedIndex] == null || transitions[directedIndex].destinationState == null
                        || transitions[directedIndex].destinationState.name != destinationName))
                {
                    throw new InvalidOperationException($"State-to-state transition index {directedIndex} does not target '{destinationName}'.");
                }
                source.RemoveTransition(transitions[directedIndex]);
                return;
            }
            var index = @params["transitionIndex"]?.Value<int?>() ?? -1;
            if (index < 0)
            {
                var destination = @params["destinationStateName"]?.ToString() ?? @params["stateName"]?.ToString() ?? "";
                var transitions = layer.stateMachine.anyStateTransitions ?? Array.Empty<AnimatorStateTransition>();
                if (transitions.Count(item => item != null && item.destinationState != null && item.destinationState.name == destination) > 1)
                    throw new InvalidOperationException("Transition destination is ambiguous; pass transitionIndex.");
                index = Array.FindIndex(transitions, item => item != null && item.destinationState != null && item.destinationState.name == destination);
            }
            if (index < 0 || index >= (layer.stateMachine.anyStateTransitions?.Length ?? 0))
            {
                throw new InvalidOperationException("Any-State transition not found. Pass transitionIndex or destinationStateName.");
            }
            layer.stateMachine.RemoveAnyStateTransition(layer.stateMachine.anyStateTransitions[index]);
        }

        private static void ValidateTransitionPreview(AnimatorController controller, JObject @params)
        {
            if (controller == null)
            {
                throw new InvalidOperationException("FX AnimatorController is required to validate a transition preview.");
            }
            var layer = FindLayer(controller, Required(@params, "layerName"));
            var action = NormalizeAction(@params["action"]?.ToString() ?? "");
            var destinationName = (@params["destinationStateName"]?.ToString() ?? @params["stateName"]?.ToString() ?? "").Trim();
            var sourceName = (@params["sourceStateName"]?.ToString() ?? "").Trim();
            if (!string.IsNullOrWhiteSpace(sourceName)
                && AvatarPrimitiveCrudCore.FindState(layer.stateMachine, sourceName) == null)
            {
                throw new InvalidOperationException($"Source state not found: {sourceName}");
            }
            if (action == "delete_transition" && string.IsNullOrWhiteSpace(destinationName)
                && (@params["transitionIndex"]?.Value<int?>() ?? -1) < 0)
            {
                throw new InvalidOperationException("Pass transitionIndex or destinationStateName to select one exact transition.");
            }
            if (action == "ensure_transition")
            {
                destinationName = Required(@params, "destinationStateName", "stateName");
                if (AvatarPrimitiveCrudCore.FindState(layer.stateMachine, destinationName) == null)
                {
                    throw new InvalidOperationException($"Destination state not found: {destinationName}");
                }
            }
            else if (!string.IsNullOrWhiteSpace(sourceName))
            {
                var source = AvatarPrimitiveCrudCore.FindState(layer.stateMachine, sourceName)
                    ?? throw new InvalidOperationException($"Source state not found: {sourceName}");
                var transitions = source.transitions ?? Array.Empty<AnimatorStateTransition>();
                var index = @params["transitionIndex"]?.Value<int?>() ?? -1;
                if (index < 0)
                {
                    if (transitions.Count(item => item != null && item.destinationState != null
                        && (string.IsNullOrWhiteSpace(destinationName) || item.destinationState.name == destinationName)) > 1)
                        throw new InvalidOperationException("Transition destination is ambiguous; pass transitionIndex.");
                    index = Array.FindIndex(transitions, item => item != null && item.destinationState != null
                        && (string.IsNullOrWhiteSpace(destinationName) || item.destinationState.name == destinationName));
                }
                if (index < 0 || index >= transitions.Length || transitions[index] == null || transitions[index].destinationState == null)
                {
                    throw new InvalidOperationException($"State-to-state transition not found: {sourceName} -> {destinationName}.");
                }
                if (!string.IsNullOrWhiteSpace(destinationName) && transitions[index].destinationState.name != destinationName)
                {
                    throw new InvalidOperationException($"State-to-state transition index {index} does not target '{destinationName}'.");
                }
            }
            else if (action == "delete_transition")
            {
                var transitions = layer.stateMachine.anyStateTransitions ?? Array.Empty<AnimatorStateTransition>();
                var index = @params["transitionIndex"]?.Value<int?>() ?? -1;
                if (index < 0)
                {
                    if (transitions.Count(item => item != null && item.destinationState != null
                        && (string.IsNullOrWhiteSpace(destinationName) || item.destinationState.name == destinationName)) > 1)
                        throw new InvalidOperationException("Transition destination is ambiguous; pass transitionIndex.");
                    index = Array.FindIndex(transitions, item => item != null && item.destinationState != null
                        && (string.IsNullOrWhiteSpace(destinationName) || item.destinationState.name == destinationName));
                }
                if (index < 0 || index >= transitions.Length || transitions[index] == null || transitions[index].destinationState == null)
                {
                    throw new InvalidOperationException($"Any-State transition not found. Pass transitionIndex or destinationStateName.");
                }
                if (!string.IsNullOrWhiteSpace(destinationName) && transitions[index].destinationState.name != destinationName)
                {
                    throw new InvalidOperationException($"Any-State transition index {index} does not target '{destinationName}'.");
                }
            }
            foreach (var condition in ReadConditions(@params))
            {
                if (!(controller.parameters ?? Array.Empty<AnimatorControllerParameter>())
                    .Any(parameter => parameter != null && parameter.name == condition.parameter))
                {
                    throw new InvalidOperationException($"Transition condition parameter not found: {condition.parameter}");
                }
            }
        }

        private static List<ConditionSpec> ReadConditions(JObject @params)
        {
            var result = new List<ConditionSpec>();
            if (@params["conditions"] is JArray conditions)
            {
                foreach (var item in conditions.OfType<JObject>())
                {
                    result.Add(new ConditionSpec
                    {
                        parameter = item["parameter"]?.ToString() ?? item["parameterName"]?.ToString() ?? "",
                        mode = AvatarAuthoringCrudCore.ParseConditionMode(item["mode"]?.ToString() ?? "Equals"),
                        threshold = item["threshold"]?.Value<float?>() ?? 0f
                    });
                }
            }
            else if (@params["parameterName"] != null)
            {
                result.Add(new ConditionSpec
                {
                    parameter = @params["parameterName"].ToString(),
                    mode = AvatarAuthoringCrudCore.ParseConditionMode(@params["conditionMode"]?.ToString() ?? "Equals"),
                    threshold = @params["threshold"]?.Value<float?>() ?? 0f
                });
            }
            foreach (var item in result)
            {
                if (string.IsNullOrWhiteSpace(item.parameter))
                {
                    throw new InvalidOperationException("Transition condition parameter is required.");
                }
            }
            return result;
        }

        private static string Required(JObject @params, params string[] names)
        {
            foreach (var name in names)
            {
                var value = (@params[name]?.ToString() ?? "").Trim();
                if (!string.IsNullOrWhiteSpace(value))
                {
                    return value;
                }
            }
            throw new InvalidOperationException($"{string.Join(" or ", names)} is required.");
        }

        private class ConditionSpec
        {
            public string parameter;
            public AnimatorConditionMode mode;
            public float threshold;
        }
    }
}
