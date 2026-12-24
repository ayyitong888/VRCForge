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
    internal static class AvatarDescriptorCrudCore
    {
        internal static VRCAvatarDescriptor ResolveAvatarDescriptor(string avatarPath)
        {
            return AvatarAuthoringCrudCore.ResolveAvatarDescriptor(avatarPath);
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
                var descriptor = AvatarDescriptorCrudCore.ResolveAvatarDescriptor(@params["avatarPath"]?.ToString() ?? "");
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
                var descriptor = AvatarDescriptorCrudCore.ResolveAvatarDescriptor(@params["avatarPath"]?.ToString() ?? "");
                var preview = @params["preview"]?.Value<bool?>() ?? false;
                avatarPath = AvatarPrimitiveCrudCore.GetTransformPath(descriptor.transform);
                beforeScene = ComponentCrudCore.ResolveSavedSceneFor(descriptor.gameObject);
                descriptorGlobalObjectId = GlobalObjectId.GetGlobalObjectIdSlow(descriptor).ToString();
                beforeJson = EditorJsonUtility.ToJson(descriptor);
                var plan = BuildPlan(descriptor, @params);
                var sourceDescriptor = string.IsNullOrWhiteSpace(plan.sourceDescriptorAvatarPath)
                    ? null
                    : AvatarDescriptorCrudCore.ResolveAvatarDescriptor(plan.sourceDescriptorAvatarPath);
                var referenceRemap = sourceDescriptor == null
                    ? null
                    : BuildDescriptorReferenceRemap(sourceDescriptor, descriptor);
                var eyeLookSourceDescriptor = string.IsNullOrWhiteSpace(plan.eyeLookSettingsSourceAvatarPath)
                    ? null
                    : AvatarDescriptorCrudCore.ResolveAvatarDescriptor(plan.eyeLookSettingsSourceAvatarPath);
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
                var sourceDescriptor = AvatarDescriptorCrudCore.ResolveAvatarDescriptor(
                    @params["sourceDescriptorAvatarPath"].ToString());
                if (ReferenceEquals(sourceDescriptor, descriptor))
                {
                    throw new InvalidOperationException("The descriptor source and target must be different avatars.");
                }
                descriptorSourcePath = AvatarPrimitiveCrudCore.GetTransformPath(sourceDescriptor.transform);
            }
            if (@params["eyeLookSettingsSourceAvatarPath"] != null)
            {
                var sourceDescriptor = AvatarDescriptorCrudCore.ResolveAvatarDescriptor(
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
                var descriptor = AvatarDescriptorCrudCore.ResolveAvatarDescriptor(@params["avatarPath"]?.ToString() ?? "");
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
                var descriptor = AvatarDescriptorCrudCore.ResolveAvatarDescriptor(@params["avatarPath"]?.ToString() ?? "");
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
}
