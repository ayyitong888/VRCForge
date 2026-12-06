using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text;
using VRCForge.Core.MCP;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.Animations;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.SceneManagement;

namespace VRCForge.Editor
{
    [VRCForgeCommand(
        toolId: "vrc_atomic_reference_rename",
        PreviewMode = VRCForgePreviewMode.Explicit,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Preview or atomically migrate one fixed-schema avatar object or parameter reference set."
    )]
    public static class AtomicReferenceRenameTool
    {
        public enum OperationKind { game_object, parameter }

        public class Parameters
        {
            [VRCForgeInput("Operation kind.", IsRequired = true)] public OperationKind operationKind { get; set; }
            [VRCForgeInput("Saved scene asset path.", IsRequired = true)] public string scenePath { get; set; } = "";
            [VRCForgeInput("Selected avatar hierarchy path.", IsRequired = true)] public string avatarPath { get; set; } = "";
            [VRCForgeInput("Return the rename plan without mutation.", IsRequired = true)] public bool preview { get; set; }
            [VRCForgeInput("Must be false for preview and true for apply.", IsRequired = true)] public bool saveScene { get; set; }
            [VRCForgeInput("Object target path; required only for game_object.", IsRequired = false)] public string targetObjectPath { get; set; } = "";
            [VRCForgeInput("Replacement object name; required only for game_object.", IsRequired = false)] public string newName { get; set; } = "";
            [VRCForgeInput("Existing parameter name; required only for parameter.", IsRequired = false)] public string oldParameterName { get; set; } = "";
            [VRCForgeInput("Replacement parameter name; required only for parameter.", IsRequired = false)] public string newParameterName { get; set; } = "";
            [VRCForgeInput("Loaded scene and target instance from preview.", IsRequired = false)] public object previewInstances { get; set; }
            [VRCForgeInput("Object identity from the approved preview.", IsRequired = false)] public string previewTargetObjectId { get; set; }
            [VRCForgeInput("Parameter definition asset GUID from the approved preview.", IsRequired = false)] public string previewDefinitionAssetGuid { get; set; }
            [VRCForgeInput("Optional project path binding.", IsRequired = false)] public string expectedProjectPath { get; set; } = "";
            [VRCForgeInput("Optional scene GUID binding.", IsRequired = false)] public string expectedSceneGuid { get; set; } = "";
            [VRCForgeInput("Optional avatar GlobalObjectId binding.", IsRequired = false)] public string expectedAvatarObjectId { get; set; } = "";
        }

        internal const string ToolName = "vrc_atomic_reference_rename";
        private const string ResultSchema = "vrcforge.atomic_reference_rename.v1";
        private const string ObjectOperation = "game_object";
        private const string ParameterOperation = "parameter";
        private const string DescriptorType = "VRC.SDK3.Avatars.Components.VRCAvatarDescriptor";
        private const string ExpressionParametersType =
            "VRC.SDK3.Avatars.ScriptableObjects.VRCExpressionParameters";
        private const string ExpressionsMenuType =
            "VRC.SDK3.Avatars.ScriptableObjects.VRCExpressionsMenu";
        private const string ContactReceiverType =
            "VRC.SDK3.Dynamics.Contact.Components.VRCContactReceiver";
        private const string PhysBoneType =
            "VRC.SDK3.Dynamics.PhysBone.Components.VRCPhysBone";
        private const string ParameterDriverType =
            "VRC.SDK3.Avatars.Components.VRCAvatarParameterDriver";
        private const string RegisteredFeatureType = "VF.Model.VRCFury";
        private const int MaxAssets = 4096;
        private const int MaxReferences = 16384;
        private const int MaxUnhandledPreviewFiles = 10;
        private const long MaxBackupAssetBytes = 64L * 1024L * 1024L;
        private const long MaxBackupTotalBytes = 256L * 1024L * 1024L;
        private const int MaxExactWriteAttempts = 4;
        private const int ExactWriteRetryMilliseconds = 25;

        private static readonly HashSet<string> CommonKeys = new HashSet<string>(
            new[] { "operationKind", "scenePath", "avatarPath", "preview", "saveScene" },
            StringComparer.Ordinal);

        private static readonly HashSet<string> ObjectKeys = new HashSet<string>(
            new[] { "targetObjectPath", "newName" },
            StringComparer.Ordinal);

        private static readonly HashSet<string> ParameterKeys = new HashSet<string>(
            new[] { "oldParameterName", "newParameterName" },
            StringComparer.Ordinal);

        private static readonly HashSet<string> ExpectedKeys = new HashSet<string>(
            new[]
            {
                "expectedProjectPath",
                "expectedSceneGuid",
                "expectedAvatarObjectId",
            },
            StringComparer.Ordinal);

        private static readonly string[] FixedRegisteredStringPaths =
        {
            "content.globalParam",
            "content.driveGlobalParam"
        };

        public static object HandleCommand(JObject @params)
        {
            var mutationStarted = false;
            try
            {
                var parameters = @params
                    ?? throw new AtomicReferenceRenameException(
                        "Atomic reference rename arguments are required.");
                var preview = ReadStrictBoolean(parameters, "preview");
                var saveScene = ReadStrictBoolean(parameters, "saveScene");
                if (preview && saveScene)
                {
                    throw new AtomicReferenceRenameException(
                        "Atomic reference rename preview cannot save a scene.");
                }
                if (!preview && !saveScene)
                {
                    throw new AtomicReferenceRenameException(
                        "saveScene must be true for atomic reference rename apply.");
                }

                var request = ParseRequest(parameters, preview);
                var snapshot = BuildPreview(request, enforceApplyPreconditions: !preview
                    || request.PreviewTargetObjectId != null || request.PreviewDefinitionAssetGuid != null);
                if (preview)
                {
                    return VRCForgeToolResult.Completed(
                        "Atomic reference rename preview completed.",
                        snapshot.BuildPreviewPayload());
                }

                ValidateExpected(parameters, snapshot);
                return Apply(snapshot, ref mutationStarted);
            }
            catch (Exception exception)
            {
                return Failure(exception, mutationStarted, !mutationStarted);
            }
        }

        private static RenameRequest ParseRequest(JObject parameters, bool preview)
        {
            var operation = ReadRequiredText(parameters, "operationKind", 32);
            if (operation != ObjectOperation && operation != ParameterOperation)
            {
                throw new AtomicReferenceRenameException("operationKind is unsupported.");
            }

            var operationKeys = operation == ObjectOperation ? ObjectKeys : ParameterKeys;
            var allowed = new HashSet<string>(CommonKeys, StringComparer.Ordinal);
            allowed.UnionWith(operationKeys);
            if (operation == ObjectOperation) allowed.Add("previewInstances");
            allowed.Add(operation == ObjectOperation ? "previewTargetObjectId" : "previewDefinitionAssetGuid");
            if (!preview)
            {
                allowed.UnionWith(ExpectedKeys);
            }
            if (parameters.Properties().Any(property => !allowed.Contains(property.Name)))
            {
                throw new AtomicReferenceRenameException(
                    "Atomic reference rename arguments contain unsupported fields.");
            }
            if (CommonKeys.Concat(operationKeys)
                .Any(key => parameters.Property(key, StringComparison.Ordinal) == null))
            {
                throw new AtomicReferenceRenameException(
                    "Atomic reference rename arguments are incomplete.");
            }

            var request = new RenameRequest
            {
                OperationKind = operation,
                PreviewInstances = parameters["previewInstances"] as JObject,
                PreviewTargetObjectId = parameters["previewTargetObjectId"]?.ToString(),
                PreviewDefinitionAssetGuid = parameters["previewDefinitionAssetGuid"]?.ToString(),
                ScenePath = NormalizeScenePath(ReadRequiredText(parameters, "scenePath", 512)),
                AvatarPath = NormalizeHierarchyPath(
                    ReadRequiredText(parameters, "avatarPath", 512),
                    "avatarPath")
            };
            if (operation == ObjectOperation)
            {
                request.TargetObjectPath = NormalizeHierarchyPath(
                    ReadRequiredText(parameters, "targetObjectPath", 512),
                    "targetObjectPath");
                request.NewName = NormalizeObjectName(
                    ReadRequiredText(parameters, "newName", 128));
                if (request.TargetObjectPath == request.AvatarPath
                    || !request.TargetObjectPath.StartsWith(
                        request.AvatarPath + "/",
                        StringComparison.Ordinal))
                {
                    throw new AtomicReferenceRenameException(
                        "The object target must be below the selected avatar.");
                }
                request.OldName = request.TargetObjectPath.Split('/').Last();
                if (request.OldName == request.NewName)
                {
                    throw new AtomicReferenceRenameException("The object name is unchanged.");
                }
                request.TargetAfter = request.TargetObjectPath.Substring(
                    0,
                    request.TargetObjectPath.Length - request.OldName.Length) + request.NewName;
                request.TargetBefore = request.TargetObjectPath;
            }
            else
            {
                request.OldParameterName = NormalizeParameterName(
                    ReadRequiredText(parameters, "oldParameterName", 128),
                    "oldParameterName");
                request.NewParameterName = NormalizeParameterName(
                    ReadRequiredText(parameters, "newParameterName", 128),
                    "newParameterName");
                if (request.OldParameterName == request.NewParameterName)
                {
                    throw new AtomicReferenceRenameException("The parameter name is unchanged.");
                }
                request.TargetBefore = request.OldParameterName;
                request.TargetAfter = request.NewParameterName;
            }
            return request;
        }

        private static RenameSnapshot BuildPreview(RenameRequest request, bool enforceApplyPreconditions)
        {
            SavedSceneSnapshot scene;
            try
            {
                scene = SceneObjectCopyCore.ResolveSavedSceneOwner(
                    request.ScenePath,
                    "atomic reference rename scene");
            }
            catch (SceneObjectCopyException exc)
            {
                throw enforceApplyPreconditions
                    ? new AtomicReferenceRenameException(exc.Message, "target_changed")
                    : new AtomicReferenceRenameException(exc.Message);
            }
            if (scene.Handle == 0)
            {
                throw new AtomicReferenceRenameException("The selected scene handle is invalid.");
            }

            GameObject avatar;
            try
            {
                avatar = SceneObjectCopyCore.ResolveUniqueGameObject(
                    scene.Scene,
                    request.AvatarPath,
                    "selected avatar");
            }
            catch (SceneObjectCopyException exc)
            {
                throw enforceApplyPreconditions
                    ? new AtomicReferenceRenameException(exc.Message, "target_changed")
                    : new AtomicReferenceRenameException(exc.Message);
            }

            var descriptor = ResolveExactComponent(avatar, DescriptorType, "selected avatar descriptor");
            var avatarId = StableObjectId(avatar, "selected avatar");

            var snapshot = new RenameSnapshot
            {
                Request = request,
                Scene = scene,
                DirtyBefore = scene.Dirty,
                Avatar = avatar,
                Descriptor = descriptor,
                AvatarObjectId = avatarId,
                ObjectCount = avatar.GetComponentsInChildren<Transform>(true).Length
            };

            var context = new ScanContext(snapshot);
            if (request.OperationKind == ObjectOperation)
            {
                ScanObjectRename(context, enforceApplyPreconditions);
            }
            else
            {
                ScanParameterRename(context, enforceApplyPreconditions);
            }
            FinalizePreview(context);
            return snapshot;
        }

        private static void ScanObjectRename(ScanContext context, bool enforceApplyPreconditions)
        {
            var request = context.Snapshot.Request;
            var scene = context.Snapshot.Scene;
            var avatar = context.Snapshot.Avatar;
            GameObject target;
            if (enforceApplyPreconditions)
            {
                target = GlobalObjectId.TryParse(request.PreviewTargetObjectId ?? string.Empty, out var id)
                    ? GlobalObjectId.GlobalObjectIdentifierToObjectSlow(id) as GameObject : null;
                var instances = request.PreviewInstances;
                if ((int?)instances?["previewSceneHandle"] == scene.Handle
                    && (string)instances["previewEditorSession"] == EditorAnalyticsSessionInfo.id.ToString()
                    && target?.GetInstanceID() != (int?)instances["previewTargetId"])
                {
                    var relativePath = request.TargetObjectPath.Substring(request.AvatarPath.Length + 1);
                    var hasReplacement = target != null || avatar.transform.Find(relativePath) != null;
                    throw new AtomicReferenceRenameException(hasReplacement
                        ? "预览时的物体已删除，现在这个是新建的" : "预览时的物体已删除", "target_changed");
                }
                if (target == null || target.scene != scene.Scene
                    || SceneObjectCopyCore.GetHierarchyPath(target.transform) != request.TargetObjectPath)
                    throw new AtomicReferenceRenameException("The previewed rename target was replaced, moved or renamed.", "target_changed");
            }
            else
                target = SceneObjectCopyCore.ResolveUniqueGameObject(scene.Scene, request.TargetObjectPath, "atomic rename object target");
            if (!target.transform.IsChildOf(avatar.transform) || ReferenceEquals(target, avatar))
            {
                throw new AtomicReferenceRenameException(
                    "The object target escaped the selected avatar subtree.",
                    enforceApplyPreconditions ? "target_changed" : "atomic_reference_rename_rejected");
            }
            var siblings = target.transform.parent.Cast<Transform>()
                .Where(candidate => !ReferenceEquals(candidate, target.transform)
                    && string.Equals(candidate.name, request.NewName, StringComparison.Ordinal))
                .ToList();
            if (siblings.Count != 0)
            {
                throw new AtomicReferenceRenameException(
                    "The renamed hierarchy path would be ambiguous.",
                    "target_name_occupied");
            }

            var targetId = StableObjectId(target, "atomic rename object target");
            var parentId = StableObjectId(target.transform.parent.gameObject, "atomic rename parent");
            context.Snapshot.TargetObject = target;
            context.Snapshot.Target = new JObject
            {
                ["kind"] = ObjectOperation,
                ["objectPath"] = request.TargetObjectPath,
                ["objectId"] = targetId,
                ["previewInstances"] = new JObject
                {
                    ["previewEditorSession"] = EditorAnalyticsSessionInfo.id.ToString(),
                    ["previewSceneHandle"] = scene.Handle,
                    ["previewTargetId"] = target.GetInstanceID()
                },
                ["parentObjectId"] = parentId,
                ["newObjectPath"] = request.TargetAfter
            };
            context.AddReference(
                "hierarchy_object",
                request.ScenePath,
                target,
                "m_Name",
                request.TargetObjectPath,
                request.TargetAfter,
                () =>
                {
                    Undo.RecordObject(target, "VRCForge: Rename avatar object");
                    target.name = request.NewName;
                    EditorUtility.SetDirty(target);
                });

            var controllers = ResolveAvatarControllers(context.Snapshot.Descriptor);
            var clips = new HashSet<AnimationClip>();
            var masks = new HashSet<AvatarMask>();
            foreach (var controller in controllers)
            {
                CollectControllerObjectAssets(controller, clips, masks);
            }
            foreach (var clip in clips.OrderBy(AssetPath, StringComparer.Ordinal))
            {
                ScanAnimationClipObjectBindings(context, clip);
            }
            foreach (var mask in masks.OrderBy(AssetPath, StringComparer.Ordinal))
            {
                ScanAvatarMaskPaths(context, mask);
            }
        }

        private static void ScanAnimationClipObjectBindings(ScanContext context, AnimationClip clip)
        {
            RequireMutableAsset(clip, "animation clip");
            var request = context.Snapshot.Request;
            var avatarRelativeTarget = request.TargetObjectPath.Substring(
                request.AvatarPath.Length + 1);
            var avatarRelativeAfter = request.TargetAfter.Substring(request.AvatarPath.Length + 1);
            var floatBindings = AnimationUtility.GetCurveBindings(clip);
            for (var index = 0; index < floatBindings.Length; index++)
            {
                var binding = floatBindings[index];
                if (!PathMatchesPrefix(binding.path, avatarRelativeTarget))
                {
                    continue;
                }
                var beforeRelative = binding.path;
                var afterRelative = ReplacePathPrefix(
                    beforeRelative,
                    avatarRelativeTarget,
                    avatarRelativeAfter);
                var beforeFull = request.AvatarPath + "/" + beforeRelative;
                var afterFull = request.AvatarPath + "/" + afterRelative;
                var captured = binding;
                var curve = AnimationUtility.GetEditorCurve(clip, captured);
                context.AddReference(
                    "animation_binding",
                    AssetPath(clip),
                    clip,
                    "floatBindings[" + index.ToString(CultureInfo.InvariantCulture) + "]|"
                        + captured.type.AssemblyQualifiedName + "|" + captured.propertyName,
                    beforeFull,
                    afterFull,
                    () =>
                    {
                        Undo.RegisterCompleteObjectUndo(clip, "VRCForge: Rename animation path");
                        AnimationUtility.SetEditorCurve(clip, captured, null);
                        captured.path = afterRelative;
                        AnimationUtility.SetEditorCurve(clip, captured, curve);
                        EditorUtility.SetDirty(clip);
                    });
            }

            var objectBindings = AnimationUtility.GetObjectReferenceCurveBindings(clip);
            for (var index = 0; index < objectBindings.Length; index++)
            {
                var binding = objectBindings[index];
                if (!PathMatchesPrefix(binding.path, avatarRelativeTarget))
                {
                    continue;
                }
                var beforeRelative = binding.path;
                var afterRelative = ReplacePathPrefix(
                    beforeRelative,
                    avatarRelativeTarget,
                    avatarRelativeAfter);
                var beforeFull = request.AvatarPath + "/" + beforeRelative;
                var afterFull = request.AvatarPath + "/" + afterRelative;
                var captured = binding;
                var keys = AnimationUtility.GetObjectReferenceCurve(clip, captured);
                context.AddReference(
                    "animation_binding",
                    AssetPath(clip),
                    clip,
                    "objectBindings[" + index.ToString(CultureInfo.InvariantCulture) + "]|"
                        + captured.type.AssemblyQualifiedName + "|" + captured.propertyName,
                    beforeFull,
                    afterFull,
                    () =>
                    {
                        Undo.RegisterCompleteObjectUndo(clip, "VRCForge: Rename animation path");
                        AnimationUtility.SetObjectReferenceCurve(clip, captured, null);
                        captured.path = afterRelative;
                        AnimationUtility.SetObjectReferenceCurve(clip, captured, keys);
                        EditorUtility.SetDirty(clip);
                    });
            }
        }

        private static void ScanAvatarMaskPaths(ScanContext context, AvatarMask mask)
        {
            RequireMutableAsset(mask, "avatar mask");
            var request = context.Snapshot.Request;
            var avatarRelativeTarget = request.TargetObjectPath.Substring(
                request.AvatarPath.Length + 1);
            var avatarRelativeAfter = request.TargetAfter.Substring(request.AvatarPath.Length + 1);
            for (var index = 0; index < mask.transformCount; index++)
            {
                var path = mask.GetTransformPath(index);
                if (!PathMatchesPrefix(path, avatarRelativeTarget))
                {
                    continue;
                }
                var afterRelative = ReplacePathPrefix(
                    path,
                    avatarRelativeTarget,
                    avatarRelativeAfter);
                var beforeFull = request.AvatarPath + "/" + path;
                var afterFull = request.AvatarPath + "/" + afterRelative;
                var capturedIndex = index;
                context.AddReference(
                    "avatar_mask_transform",
                    AssetPath(mask),
                    mask,
                    "transformPaths[" + index.ToString(CultureInfo.InvariantCulture) + "]",
                    beforeFull,
                    afterFull,
                    () =>
                    {
                        Undo.RegisterCompleteObjectUndo(mask, "VRCForge: Rename avatar mask path");
                        mask.SetTransformPath(capturedIndex, afterRelative);
                        EditorUtility.SetDirty(mask);
                    });
            }
        }

        private static void ScanParameterRename(ScanContext context, bool enforceApplyPreconditions)
        {
            var request = context.Snapshot.Request;
            var descriptor = context.Snapshot.Descriptor;
            var descriptorSerialized = new SerializedObject(descriptor);
            var definitions = RequireObjectReference(
                descriptorSerialized,
                "expressionParameters",
                ExpressionParametersType,
                "expression parameter definitions", enforceApplyPreconditions);
            var definitionPath = AssetPath(definitions);
            var definitionGuid = AssetDatabase.AssetPathToGUID(definitionPath).ToLowerInvariant();
            if (enforceApplyPreconditions && definitionGuid != request.PreviewDefinitionAssetGuid)
                throw new AtomicReferenceRenameException("The previewed parameter definition asset changed.", "target_changed");
            RequireMutableAsset(definitions, "expression parameter definitions");
            ScanStringArrayField(
                context,
                definitions,
                "parameters",
                "name",
                "expression_parameter",
                request.OldParameterName,
                request.NewParameterName,
                true);
            var definitionRefs = context.References.Count(reference =>
                reference.Kind == "expression_parameter");
            if (definitionRefs == 0)
            {
                throw new AtomicReferenceRenameException(
                    "The selected avatar no longer defines parameter '" + request.OldParameterName + "'.",
                    enforceApplyPreconditions ? "target_changed" : "atomic_reference_rename_rejected");
            }
            if (definitionRefs > 1)
            {
                throw new AtomicReferenceRenameException(
                    "The selected avatar must define the old parameter exactly once.");
            }

            var rootMenu = OptionalObjectReference(
                descriptorSerialized,
                "expressionsMenu",
                ExpressionsMenuType,
                "expressions menu");
            if (rootMenu != null)
            {
                ScanExpressionMenus(context, rootMenu);
            }

            var controllers = ResolveAvatarControllers(descriptor);
            foreach (var controller in controllers)
            {
                ScanAnimatorControllerParameters(context, controller);
            }
            ScanAvatarSceneComponents(context);

            context.Snapshot.Target = new JObject
            {
                ["kind"] = ParameterOperation,
                ["oldParameterName"] = request.OldParameterName,
                ["newParameterName"] = request.NewParameterName,
                ["definitionAssetGuid"] = definitionGuid
            };
        }

        private static void ScanExpressionMenus(ScanContext context, UnityEngine.Object root)
        {
            var queue = new Queue<UnityEngine.Object>();
            var visited = new HashSet<string>(StringComparer.Ordinal);
            queue.Enqueue(root);
            while (queue.Count != 0)
            {
                var menu = queue.Dequeue();
                RequireMutableAsset(menu, "expressions menu");
                var menuId = StableObjectId(menu, "expressions menu");
                if (!visited.Add(menuId))
                {
                    continue;
                }
                var serialized = new SerializedObject(menu);
                var controls = RequireArray(serialized, "controls", "expressions menu controls");
                for (var controlIndex = 0; controlIndex < controls.arraySize; controlIndex++)
                {
                    var control = controls.GetArrayElementAtIndex(controlIndex);
                    ScanFixedRelativeString(
                        context,
                        menu,
                        control,
                        "parameter.name",
                        "controls[" + controlIndex.ToString(CultureInfo.InvariantCulture)
                            + "].parameter.name",
                        "expression_menu_parameter");
                    var subParameters = control.FindPropertyRelative("subParameters");
                    if (subParameters == null || !subParameters.isArray)
                    {
                        throw new AtomicReferenceRenameException(
                            "The expressions menu sub-parameter layout is unsupported.");
                    }
                    for (var subIndex = 0; subIndex < subParameters.arraySize; subIndex++)
                    {
                        ScanFixedRelativeString(
                            context,
                            menu,
                            subParameters.GetArrayElementAtIndex(subIndex),
                            "name",
                            "controls[" + controlIndex.ToString(CultureInfo.InvariantCulture)
                                + "].subParameters[" + subIndex.ToString(CultureInfo.InvariantCulture)
                                + "].name",
                            "expression_menu_parameter");
                    }
                    var subMenu = control.FindPropertyRelative("subMenu");
                    if (subMenu == null || subMenu.propertyType != SerializedPropertyType.ObjectReference)
                    {
                        throw new AtomicReferenceRenameException(
                            "The expressions menu child layout is unsupported.");
                    }
                    if (subMenu.objectReferenceValue != null)
                    {
                        if (subMenu.objectReferenceValue.GetType().FullName != ExpressionsMenuType)
                        {
                            throw new AtomicReferenceRenameException(
                                "An expressions menu child has an unsupported type.");
                        }
                        queue.Enqueue(subMenu.objectReferenceValue);
                    }
                }
            }
        }

        private static void ScanAnimatorControllerParameters(
            ScanContext context,
            AnimatorController controller)
        {
            RequireMutableAsset(controller, "animator controller");
            var request = context.Snapshot.Request;
            var parameters = controller.parameters;
            var serialized = new SerializedObject(controller);
            var serializedParameters = RequireArray(
                serialized,
                "m_AnimatorParameters",
                "animator controller parameters");
            if (serializedParameters.arraySize != parameters.Length)
            {
                throw new AtomicReferenceRenameException(
                    "The animator controller parameter layout is inconsistent.");
            }
            for (var index = 0; index < parameters.Length; index++)
            {
                var parameter = parameters[index];
                var serializedName = serializedParameters.GetArrayElementAtIndex(index)
                    .FindPropertyRelative("m_Name");
                if (serializedName == null
                    || serializedName.propertyType != SerializedPropertyType.String
                    || serializedName.stringValue != parameter.name)
                {
                    throw new AtomicReferenceRenameException(
                        "The animator controller parameter layout is unsupported.");
                }
                if (serializedName.stringValue == request.NewParameterName)
                {
                    throw new AtomicReferenceRenameException(
                        "The new parameter already exists in an animator controller.",
                        "target_name_occupied");
                }
                if (serializedName.stringValue != request.OldParameterName)
                {
                    continue;
                }
                AddSerializedStringReference(
                    context,
                    controller,
                    serializedName,
                    "parameters[" + index.ToString(CultureInfo.InvariantCulture) + "].name",
                    "animator_parameter",
                    AssetPath(controller));
            }

            for (var layerIndex = 0; layerIndex < controller.layers.Length; layerIndex++)
            {
                var layer = controller.layers[layerIndex];
                if (layer.stateMachine == null)
                {
                    throw new AtomicReferenceRenameException(
                        "An animator controller layer has no state machine.");
                }
                ScanStateMachine(
                    context,
                    controller,
                    layer.stateMachine,
                    "layers[" + layerIndex.ToString(CultureInfo.InvariantCulture) + "].stateMachine",
                    new HashSet<int>());
            }
        }

        private static void ScanStateMachine(
            ScanContext context,
            AnimatorController controller,
            AnimatorStateMachine stateMachine,
            string propertyPrefix,
            HashSet<int> visited)
        {
            if (!visited.Add(stateMachine.GetInstanceID()))
            {
                return;
            }
            ScanTransitionArray(
                context,
                controller,
                stateMachine.anyStateTransitions,
                propertyPrefix + ".anyStateTransitions");
            ScanTransitionArray(
                context,
                controller,
                stateMachine.entryTransitions,
                propertyPrefix + ".entryTransitions");

            var states = stateMachine.states;
            for (var stateIndex = 0; stateIndex < states.Length; stateIndex++)
            {
                var state = states[stateIndex].state;
                if (state == null)
                {
                    throw new AtomicReferenceRenameException("An animator state is unresolved.");
                }
                var statePrefix = propertyPrefix + ".states["
                    + stateIndex.ToString(CultureInfo.InvariantCulture) + "]";
                ScanTransitionArray(
                    context,
                    controller,
                    state.transitions,
                    statePrefix + ".transitions");
                ScanAnimatorStateFields(context, controller, state, statePrefix);
                ScanMotion(context, controller, state.motion, statePrefix + ".motion", new HashSet<int>());
                ScanStateBehaviours(context, controller, state, statePrefix);
            }

            var children = stateMachine.stateMachines;
            for (var index = 0; index < children.Length; index++)
            {
                var child = children[index].stateMachine;
                if (child == null)
                {
                    throw new AtomicReferenceRenameException(
                        "A child animator state machine is unresolved.");
                }
                ScanStateMachine(
                    context,
                    controller,
                    child,
                    propertyPrefix + ".stateMachines["
                        + index.ToString(CultureInfo.InvariantCulture) + "]",
                    visited);
            }
        }

        private static void ScanTransitionArray(
            ScanContext context,
            AnimatorController controller,
            AnimatorTransitionBase[] transitions,
            string propertyPrefix)
        {
            var request = context.Snapshot.Request;
            for (var transitionIndex = 0; transitionIndex < transitions.Length; transitionIndex++)
            {
                var transition = transitions[transitionIndex];
                if (transition == null)
                {
                    throw new AtomicReferenceRenameException("An animator transition is unresolved.");
                }
                var conditions = transition.conditions;
                for (var conditionIndex = 0; conditionIndex < conditions.Length; conditionIndex++)
                {
                    if (conditions[conditionIndex].parameter != request.OldParameterName)
                    {
                        continue;
                    }
                    var capturedTransition = transition;
                    var capturedConditionIndex = conditionIndex;
                    context.AddReference(
                        "animator_condition",
                        AssetPath(controller),
                        transition,
                        propertyPrefix + "["
                            + transitionIndex.ToString(CultureInfo.InvariantCulture)
                            + "].conditions[" + conditionIndex.ToString(CultureInfo.InvariantCulture)
                            + "].parameter",
                        request.OldParameterName,
                        request.NewParameterName,
                        () =>
                        {
                            Undo.RegisterCompleteObjectUndo(
                                capturedTransition,
                                "VRCForge: Rename animator condition");
                            var current = capturedTransition.conditions;
                            var condition = current[capturedConditionIndex];
                            condition.parameter = request.NewParameterName;
                            current[capturedConditionIndex] = condition;
                            capturedTransition.conditions = current;
                            EditorUtility.SetDirty(controller);
                        });
                }
            }
        }

        private static void ScanAnimatorStateFields(
            ScanContext context,
            AnimatorController controller,
            AnimatorState state,
            string propertyPrefix)
        {
            ScanAnimatorStateField(
                context,
                controller,
                state,
                propertyPrefix + ".speedParameter",
                () => state.speedParameter,
                value => state.speedParameter = value);
            ScanAnimatorStateField(
                context,
                controller,
                state,
                propertyPrefix + ".mirrorParameter",
                () => state.mirrorParameter,
                value => state.mirrorParameter = value);
            ScanAnimatorStateField(
                context,
                controller,
                state,
                propertyPrefix + ".cycleOffsetParameter",
                () => state.cycleOffsetParameter,
                value => state.cycleOffsetParameter = value);
            ScanAnimatorStateField(
                context,
                controller,
                state,
                propertyPrefix + ".timeParameter",
                () => state.timeParameter,
                value => state.timeParameter = value);
        }

        private static void ScanAnimatorStateField(
            ScanContext context,
            AnimatorController controller,
            AnimatorState state,
            string propertyPath,
            Func<string> read,
            Action<string> write)
        {
            var request = context.Snapshot.Request;
            if (read() != request.OldParameterName)
            {
                return;
            }
            context.AddReference(
                "animator_state_parameter",
                AssetPath(controller),
                state,
                propertyPath,
                request.OldParameterName,
                request.NewParameterName,
                () =>
                {
                    Undo.RegisterCompleteObjectUndo(state, "VRCForge: Rename animator state parameter");
                    write(request.NewParameterName);
                    EditorUtility.SetDirty(controller);
                });
        }

        private static void ScanMotion(
            ScanContext context,
            AnimatorController controller,
            Motion motion,
            string propertyPrefix,
            HashSet<int> visited)
        {
            if (motion == null || !(motion is BlendTree tree) || !visited.Add(tree.GetInstanceID()))
            {
                return;
            }
            var request = context.Snapshot.Request;
            ScanBlendTreeField(
                context,
                controller,
                tree,
                propertyPrefix + ".blendParameter",
                () => tree.blendParameter,
                value => tree.blendParameter = value);
            ScanBlendTreeField(
                context,
                controller,
                tree,
                propertyPrefix + ".blendParameterY",
                () => tree.blendParameterY,
                value => tree.blendParameterY = value);
            var children = tree.children;
            for (var index = 0; index < children.Length; index++)
            {
                if (children[index].directBlendParameter == request.OldParameterName)
                {
                    var capturedIndex = index;
                    context.AddReference(
                        "blend_tree_parameter",
                        AssetPath(controller),
                        tree,
                        propertyPrefix + ".children["
                            + index.ToString(CultureInfo.InvariantCulture)
                            + "].directBlendParameter",
                        request.OldParameterName,
                        request.NewParameterName,
                        () =>
                        {
                            Undo.RegisterCompleteObjectUndo(tree, "VRCForge: Rename blend tree parameter");
                            var current = tree.children;
                            var child = current[capturedIndex];
                            child.directBlendParameter = request.NewParameterName;
                            current[capturedIndex] = child;
                            tree.children = current;
                            EditorUtility.SetDirty(controller);
                        });
                }
                ScanMotion(
                    context,
                    controller,
                    children[index].motion,
                    propertyPrefix + ".children["
                        + index.ToString(CultureInfo.InvariantCulture) + "].motion",
                    visited);
            }
        }

        private static void ScanBlendTreeField(
            ScanContext context,
            AnimatorController controller,
            BlendTree tree,
            string propertyPath,
            Func<string> read,
            Action<string> write)
        {
            var request = context.Snapshot.Request;
            if (read() != request.OldParameterName)
            {
                return;
            }
            context.AddReference(
                "blend_tree_parameter",
                AssetPath(controller),
                tree,
                propertyPath,
                request.OldParameterName,
                request.NewParameterName,
                () =>
                {
                    Undo.RegisterCompleteObjectUndo(tree, "VRCForge: Rename blend tree parameter");
                    write(request.NewParameterName);
                    EditorUtility.SetDirty(controller);
                });
        }

        private static void ScanStateBehaviours(
            ScanContext context,
            AnimatorController controller,
            AnimatorState state,
            string propertyPrefix)
        {
            var behaviours = state.behaviours;
            for (var behaviourIndex = 0; behaviourIndex < behaviours.Length; behaviourIndex++)
            {
                var behaviour = behaviours[behaviourIndex];
                if (behaviour == null)
                {
                    throw new AtomicReferenceRenameException("An animator state behaviour is unresolved.");
                }
                if (behaviour.GetType().FullName != ParameterDriverType)
                {
                    continue;
                }
                var serialized = new SerializedObject(behaviour);
                var parameters = RequireArray(
                    serialized,
                    "parameters",
                    "state behaviour parameters");
                for (var parameterIndex = 0; parameterIndex < parameters.arraySize; parameterIndex++)
                {
                    var element = parameters.GetArrayElementAtIndex(parameterIndex);
                    ScanFixedRelativeString(
                        context,
                        behaviour,
                        element,
                        "name",
                        propertyPrefix + ".behaviours["
                            + behaviourIndex.ToString(CultureInfo.InvariantCulture)
                            + "].parameters[" + parameterIndex.ToString(CultureInfo.InvariantCulture)
                            + "].name",
                        "state_behaviour_parameter",
                        AssetPath(controller));
                    ScanFixedRelativeString(
                        context,
                        behaviour,
                        element,
                        "source",
                        propertyPrefix + ".behaviours["
                            + behaviourIndex.ToString(CultureInfo.InvariantCulture)
                            + "].parameters[" + parameterIndex.ToString(CultureInfo.InvariantCulture)
                            + "].source",
                        "state_behaviour_parameter",
                        AssetPath(controller));
                }
            }
        }

        private static void ScanAvatarSceneComponents(ScanContext context)
        {
            var avatar = context.Snapshot.Avatar;
            var components = avatar.GetComponentsInChildren<Component>(true)
                .Where(component => component != null)
                .OrderBy(component => StableObjectId(component, "avatar component"), StringComparer.Ordinal)
                .ToList();
            foreach (var component in components)
            {
                var typeName = component.GetType().FullName;
                if (typeName == ContactReceiverType)
                {
                    ScanComponentString(
                        context,
                        component,
                        "parameter",
                        "contact_parameter");
                }
                else if (typeName == PhysBoneType)
                {
                    ScanComponentString(
                        context,
                        component,
                        "parameter",
                        "physbone_parameter");
                }
                else if (typeName == RegisteredFeatureType)
                {
                    ScanRegisteredComponent(context, component);
                }
            }
        }

        private static void ScanComponentString(
            ScanContext context,
            Component component,
            string serializedPath,
            string kind)
        {
            var serialized = new SerializedObject(component);
            var property = serialized.FindProperty(serializedPath);
            if (property == null || property.propertyType != SerializedPropertyType.String)
            {
                throw new AtomicReferenceRenameException(
                    "A fixed avatar component parameter layout is unsupported.");
            }
            AddSerializedStringReference(
                context,
                component,
                property,
                serializedPath,
                kind,
                context.Snapshot.Request.ScenePath);
        }

        private static void ScanRegisteredComponent(ScanContext context, Component component)
        {
            var serialized = new SerializedObject(component);
            var content = serialized.FindProperty("content");
            if (content == null || content.propertyType != SerializedPropertyType.ManagedReference)
            {
                throw new AtomicReferenceRenameException(
                    "A registered component has an unsupported fixed content layout.");
            }
            foreach (var path in FixedRegisteredStringPaths)
            {
                var property = serialized.FindProperty(path);
                if (property == null)
                {
                    continue;
                }
                if (property.propertyType != SerializedPropertyType.String)
                {
                    throw new AtomicReferenceRenameException(
                        "A registered component fixed field has an unsupported type.");
                }
                AddSerializedStringReference(
                    context,
                    component,
                    property,
                    path,
                    "registered_component_parameter",
                    context.Snapshot.Request.ScenePath);
            }
            var globalParams = serialized.FindProperty("content.globalParams");
            if (globalParams != null)
            {
                if (!globalParams.isArray)
                {
                    throw new AtomicReferenceRenameException(
                        "A registered component parameter list has an unsupported type.");
                }
                for (var index = 0; index < globalParams.arraySize; index++)
                {
                    var property = globalParams.GetArrayElementAtIndex(index);
                    if (property.propertyType != SerializedPropertyType.String)
                    {
                        throw new AtomicReferenceRenameException(
                            "A registered component parameter entry has an unsupported type.");
                    }
                    AddSerializedStringReference(
                        context,
                        component,
                        property,
                        "content.globalParams[" + index.ToString(CultureInfo.InvariantCulture) + "]",
                        "registered_component_parameter",
                        context.Snapshot.Request.ScenePath);
                }
            }
        }

        private static void ScanStringArrayField(
            ScanContext context,
            UnityEngine.Object owner,
            string arrayPath,
            string fieldPath,
            string kind,
            string before,
            string after,
            bool rejectAfter)
        {
            var serialized = new SerializedObject(owner);
            var array = RequireArray(serialized, arrayPath, arrayPath);
            for (var index = 0; index < array.arraySize; index++)
            {
                var property = array.GetArrayElementAtIndex(index).FindPropertyRelative(fieldPath);
                if (property == null || property.propertyType != SerializedPropertyType.String)
                {
                    throw new AtomicReferenceRenameException(
                        "A fixed parameter definition layout is unsupported.");
                }
                if (rejectAfter && property.stringValue == after)
                {
                    throw new AtomicReferenceRenameException(
                        "The new parameter is already defined.",
                        "target_name_occupied");
                }
                if (property.stringValue != before)
                {
                    continue;
                }
                AddSerializedStringReference(
                    context,
                    owner,
                    property,
                    arrayPath + "[" + index.ToString(CultureInfo.InvariantCulture) + "]." + fieldPath,
                    kind,
                    AssetPath(owner));
            }
        }

        private static void ScanFixedRelativeString(
            ScanContext context,
            UnityEngine.Object owner,
            SerializedProperty root,
            string relativePath,
            string propertyPath,
            string kind,
            string assetPath = null)
        {
            var property = root.FindPropertyRelative(relativePath);
            if (property == null || property.propertyType != SerializedPropertyType.String)
            {
                throw new AtomicReferenceRenameException(
                    "A fixed parameter reference layout is unsupported.");
            }
            AddSerializedStringReference(
                context,
                owner,
                property,
                propertyPath,
                kind,
                assetPath ?? AssetPath(owner));
        }

        private static void AddSerializedStringReference(
            ScanContext context,
            UnityEngine.Object owner,
            SerializedProperty property,
            string propertyPath,
            string kind,
            string assetPath)
        {
            var request = context.Snapshot.Request;
            if (property.stringValue != request.OldParameterName)
            {
                return;
            }
            var serializedPath = property.propertyPath;
            context.AddReference(
                kind,
                assetPath,
                owner,
                propertyPath,
                request.OldParameterName,
                request.NewParameterName,
                () =>
                {
                    Undo.RegisterCompleteObjectUndo(owner, "VRCForge: Rename parameter reference");
                    var serialized = new SerializedObject(owner);
                    var current = serialized.FindProperty(serializedPath);
                    if (current == null || current.propertyType != SerializedPropertyType.String
                        || current.stringValue != request.OldParameterName)
                    {
                        throw new AtomicReferenceRenameException(
                            "A fixed parameter reference changed before apply.",
                            "target_changed");
                    }
                    current.stringValue = request.NewParameterName;
                    if (!serialized.ApplyModifiedPropertiesWithoutUndo())
                    {
                        throw new AtomicReferenceRenameException(
                            "A fixed parameter reference did not accept its mutation.");
                    }
                    EditorUtility.SetDirty(owner);
                });
        }

        private static void FinalizePreview(ScanContext context)
        {
            var snapshot = context.Snapshot;
            if (context.References.Count == 0 || context.References.Count > MaxReferences)
            {
                throw new AtomicReferenceRenameException(
                    "The atomic reference rename mutation set is empty or exceeds its fixed bound.");
            }
            context.References.Sort(RenameReference.Compare);
            if (context.References.Zip(
                    context.References.Skip(1),
                    (left, right) => RenameReference.Compare(left, right) == 0)
                .Any(equal => equal))
            {
                throw new AtomicReferenceRenameException(
                    "The atomic reference rename mutation set contains duplicates.");
            }

            var grouped = context.References
                .GroupBy(reference => reference.AssetPath, StringComparer.Ordinal)
                .OrderBy(group => group.Key, StringComparer.Ordinal)
                .ToList();
            if (grouped.Count == 0 || grouped.Count > MaxAssets)
            {
                throw new AtomicReferenceRenameException(
                    "The atomic reference rename asset set exceeds its fixed bound.");
            }
            var handledAssets = new HashSet<string>(StringComparer.Ordinal);
            foreach (var group in grouped)
            {
                handledAssets.Add(group.Key);
                var guid = (AssetDatabase.AssetPathToGUID(group.Key) ?? string.Empty).ToLowerInvariant();
                if (guid.Length != 32)
                {
                    throw new AtomicReferenceRenameException(
                        "A target asset has no valid GUID: " + group.Key);
                }
                snapshot.Assets.Add(new RenameAssetReceipt
                {
                    AssetPath = group.Key,
                    AssetGuid = guid,
                    MutationCount = group.Count()
                });
            }
            snapshot.Assets.Sort(RenameAssetReceipt.Compare);

            var token = snapshot.Request.OperationKind == ObjectOperation
                ? snapshot.Request.OldName
                : snapshot.Request.OldParameterName;
            var tokenBytes = Encoding.UTF8.GetBytes(token);
            if (tokenBytes.Length > 0)
            {
                var registered = AssetDatabase.GetAllAssetPaths()
                    .Where(path => !string.IsNullOrWhiteSpace(path)
                        && path.StartsWith("Assets/", StringComparison.Ordinal)
                        && !AssetDatabase.IsValidFolder(path))
                    .OrderBy(path => path, StringComparer.Ordinal);
                foreach (var path in registered)
                {
                    if (handledAssets.Contains(path))
                    {
                        continue;
                    }
                    try
                    {
                        var absolute = SceneObjectCopyCore.ToAbsoluteAssetPath(path);
                        if (!File.Exists(absolute))
                        {
                            continue;
                        }
                        var info = new FileInfo(absolute);
                        if (info.Length <= 0 || info.Length > MaxBackupAssetBytes)
                        {
                            continue;
                        }
                        var bytes = File.ReadAllBytes(absolute);
                        if (ContainsBytes(bytes, tokenBytes))
                        {
                            snapshot.UnhandledFiles.Add(path);
                        }
                    }
                    catch
                    {
                        // Unreadable or non-file entries do not block recognized renames.
                    }
                }
            }

            snapshot.References.AddRange(context.References);
        }

        private static object Apply(RenameSnapshot snapshot, ref bool mutationStarted)
        {
            var backups = CaptureBackups(snapshot.Assets);
            var sceneSetup = EditorSceneManager.GetSceneManagerSetup();
            var sceneWillChange = snapshot.Assets.Any(asset =>
                asset.AssetPath == snapshot.Request.ScenePath);
            Undo.IncrementCurrentGroup();
            var undoGroup = Undo.GetCurrentGroup();
            Undo.SetCurrentGroupName("VRCForge: Atomic Reference Rename");
            try
            {
                mutationStarted = true;
                foreach (var reference in snapshot.References)
                {
                    reference.Apply();
                }
                Undo.FlushUndoRecordObjects();
                SavePlannedAssets(snapshot);
                if (sceneWillChange)
                {
                    EditorSceneManager.MarkSceneDirty(snapshot.Scene.Scene);
                    if (!EditorSceneManager.SaveScene(snapshot.Scene.Scene))
                    {
                        throw new AtomicReferenceRenameException(
                            "The atomic reference rename scene could not be saved.");
                    }
                }
                Undo.CollapseUndoOperations(undoGroup);

                var reverse = BuildPreview(snapshot.Request.Reverse(), enforceApplyPreconditions: false);
                VerifyReverseReadback(snapshot, reverse);
                var afterScene = SceneObjectCopyCore.ResolveSavedSceneOwner(
                    snapshot.Request.ScenePath,
                    "atomic reference rename saved scene");
                mutationStarted = false;
                return VRCForgeToolResult.Completed(
                    "Atomic reference rename completed.",
                    BuildApplyPayload(snapshot, reverse, afterScene));
            }
            catch (Exception exception)
            {
                try { Undo.FlushUndoRecordObjects(); }
                catch { /* File backup restoration below still decides recovery. */ }
                var restored = RestoreFailedApply(backups, sceneSetup, undoGroup);
                mutationStarted = false;
                return Failure(exception, true, restored);
            }
        }

        private static void SavePlannedAssets(RenameSnapshot snapshot)
        {
            foreach (var group in snapshot.References
                .Where(reference => reference.AssetPath != snapshot.Request.ScenePath)
                .GroupBy(reference => reference.AssetPath, StringComparer.Ordinal)
                .OrderBy(group => group.Key, StringComparer.Ordinal))
            {
                var owners = group
                    .Select(reference => reference.Owner)
                    .Where(owner => owner != null)
                    .GroupBy(owner => owner.GetInstanceID())
                    .Select(ownerGroup => ownerGroup.First())
                    .ToList();
                if (owners.Count == 0)
                {
                    throw new AtomicReferenceRenameException(
                        "A planned asset has no fixed-schema persistence owner.");
                }
                foreach (var owner in owners)
                {
                    if (!AssetDatabase.Contains(owner)
                        || AssetDatabase.GetAssetPath(owner) != group.Key)
                    {
                        throw new AtomicReferenceRenameException(
                            "A planned persistence owner escaped its approved asset.");
                    }
                }
                var asset = AssetDatabase.LoadMainAssetAtPath(group.Key);
                if (asset == null || AssetDatabase.GetAssetPath(asset) != group.Key)
                {
                    throw new AtomicReferenceRenameException(
                        "A planned asset has no stable main persistence object.");
                }
                AssetDatabase.SaveAssetIfDirty(asset);
                if (EditorUtility.IsDirty(asset) || owners.Any(EditorUtility.IsDirty))
                {
                    throw new AtomicReferenceRenameException(
                        "A planned asset remained dirty after its bounded save.");
                }
            }
        }

        private static void VerifyReverseReadback(RenameSnapshot before, RenameSnapshot reverse)
        {
            if (before.Request.OperationKind == ObjectOperation)
            {
                if (reverse.TargetObject == null
                    || reverse.Target.Value<string>("objectId") != before.Target.Value<string>("objectId")
                    || reverse.TargetObject.name != before.Request.NewName)
                {
                    throw new AtomicReferenceRenameException(
                        "Atomic reference rename readback did not find the renamed target object.");
                }
            }
            else if (reverse.Target.Value<string>("definitionAssetGuid") != before.Target.Value<string>("definitionAssetGuid"))
            {
                throw new AtomicReferenceRenameException(
                    "Atomic reference rename readback did not find the renamed parameter definition.");
            }

            var reverseByKey = new Dictionary<string, RenameReference>(StringComparer.Ordinal);
            foreach (var item in reverse.References)
            {
                var key = item.Kind + "\n" + item.AssetPath + "\n" + item.ObjectId + "\n" + item.PropertyPath;
                reverseByKey[key] = item;
            }
            foreach (var expected in before.References)
            {
                var key = expected.Kind + "\n" + expected.AssetPath + "\n" + expected.ObjectId + "\n" + expected.PropertyPath;
                if (!reverseByKey.TryGetValue(key, out var actual)
                    || actual.Before != expected.After
                    || actual.After != expected.Before)
                {
                    throw new AtomicReferenceRenameException(
                        "Atomic reference rename readback did not confirm all renamed references.");
                }
            }
        }

        private static List<AssetBackup> CaptureBackups(IEnumerable<RenameAssetReceipt> assets)
        {
            var result = new List<AssetBackup>();
            long total = 0;
            foreach (var asset in assets)
            {
                var absolute = SceneObjectCopyCore.ToAbsoluteAssetPath(asset.AssetPath);
                var file = File.ReadAllBytes(absolute);
                var meta = File.ReadAllBytes(absolute + ".meta");
                if (file.LongLength > MaxBackupAssetBytes || meta.LongLength > MaxBackupAssetBytes)
                {
                    throw new AtomicReferenceRenameException(
                        "A mutation target exceeds the fixed rollback bound.");
                }
                total += file.LongLength + meta.LongLength;
                if (total > MaxBackupTotalBytes)
                {
                    throw new AtomicReferenceRenameException(
                        "The rollback set exceeds its fixed bound.");
                }
                result.Add(new AssetBackup
                {
                    AssetPath = asset.AssetPath,
                    FileBytes = file,
                    MetaBytes = meta
                });
            }
            return result;
        }

        private static bool RestoreFailedApply(
            IEnumerable<AssetBackup> backups,
            SceneSetup[] sceneSetup,
            int undoGroup)
        {
            try
            {
                Undo.RevertAllDownToGroup(undoGroup);
            }
            catch
            {
                // Byte restoration below is authoritative.
            }
            try
            {
                foreach (var backup in backups)
                {
                    var absolute = SceneObjectCopyCore.ToAbsoluteAssetPath(backup.AssetPath);
                    WriteExactFile(absolute, backup.FileBytes, true);
                    WriteExactFile(absolute + ".meta", backup.MetaBytes, false);
                }
                foreach (var backup in backups)
                {
                    AssetDatabase.ImportAsset(
                        backup.AssetPath,
                        ImportAssetOptions.ForceSynchronousImport | ImportAssetOptions.ForceUpdate);
                }
                EditorSceneManager.RestoreSceneManagerSetup(sceneSetup);
                return true;
            }
            catch
            {
                return false;
            }
        }

        private static void WriteExactFile(
            string path,
            byte[] bytes,
            bool allowIdentityReplacement)
        {
            IOException sharingFailure = null;
            for (var attempt = 0; attempt < MaxExactWriteAttempts; attempt++)
            {
                try
                {
                    using (var stream = new FileStream(
                        path,
                        FileMode.Create,
                        FileAccess.Write,
                        FileShare.None))
                    {
                        stream.Write(bytes, 0, bytes.Length);
                        stream.Flush(true);
                    }
                    return;
                }
                catch (IOException exception)
                {
                    var code = exception.HResult & 0xffff;
                    if ((code != 32 && code != 33)
                        || attempt == MaxExactWriteAttempts - 1)
                    {
                        sharingFailure = exception;
                        break;
                    }
                    System.Threading.Thread.Sleep(ExactWriteRetryMilliseconds);
                }
            }
            if (!allowIdentityReplacement || sharingFailure == null)
            {
                throw sharingFailure ?? new IOException(
                    "Exact file restoration did not complete.");
            }
            var temporaryPath = path + ".vrcforge-restore-"
                + Guid.NewGuid().ToString("N") + ".tmp";
            try
            {
                using (var stream = new FileStream(
                    temporaryPath,
                    FileMode.CreateNew,
                    FileAccess.Write,
                    FileShare.None,
                    4096,
                    FileOptions.WriteThrough))
                {
                    stream.Write(bytes, 0, bytes.Length);
                    stream.Flush(true);
                }
                File.Replace(temporaryPath, path, null);
            }
            finally
            {
                if (File.Exists(temporaryPath))
                {
                    File.Delete(temporaryPath);
                }
            }
        }

        private static JObject BuildApplyPayload(
            RenameSnapshot before,
            RenameSnapshot reverse,
            SavedSceneSnapshot afterScene)
        {
            var scene = new JObject
            {
                ["path"] = before.Scene.Path,
                ["guid"] = before.Scene.Guid,
                ["handle"] = before.Scene.Handle,
                ["dirtyBefore"] = before.DirtyBefore,
                ["dirtyAfter"] = afterScene.Scene.isDirty
            };
            var readback = reverse.BuildCanonicalReadback();
            return new JObject
            {
                ["schema"] = ResultSchema,
                ["ok"] = true,
                ["preview"] = false,
                ["verified"] = true,
                ["changed"] = true,
                ["saved"] = true,
                ["mutationCount"] = before.References.Count,
                ["projectPath"] = CurrentProjectPath(),
                ["operation"] = before.BuildOperationPayload(),
                ["scene"] = scene,
                ["avatar"] = before.BuildAvatarPayload(),
                ["target"] = before.Target.DeepClone(),
                ["assets"] = before.BuildAssetsPayload(),
                ["references"] = before.BuildReferencesPayload(),
                ["unhandledFileCount"] = before.UnhandledFiles.Count,
                ["unhandledFiles"] = new JArray(before.UnhandledFiles.Take(MaxUnhandledPreviewFiles)),
                ["readback"] = readback,
                ["readbackExact"] = true,
                ["checkpointRestoreRequired"] = false
            };
        }

        private static void ValidateExpected(JObject parameters, RenameSnapshot snapshot)
        {
            var expectedProjectPath = parameters["expectedProjectPath"];
            if (expectedProjectPath != null
                && expectedProjectPath.Type == JTokenType.String
                && !string.IsNullOrWhiteSpace(expectedProjectPath.Value<string>())
                && !SceneObjectCopyCore.MatchesCurrentProject(expectedProjectPath.Value<string>()))
            {
                throw new AtomicReferenceRenameException(
                    "Atomic reference rename project changed after preview.",
                    "project_mismatch");
            }
            var expectedSceneGuid = parameters["expectedSceneGuid"];
            if (expectedSceneGuid != null
                && expectedSceneGuid.Type == JTokenType.String
                && !string.IsNullOrWhiteSpace(expectedSceneGuid.Value<string>())
                && !string.Equals(expectedSceneGuid.Value<string>(), snapshot.Scene.Guid, StringComparison.OrdinalIgnoreCase))
            {
                throw new AtomicReferenceRenameException(
                    "Atomic reference rename scene changed after preview.",
                    "target_changed");
            }
            var expectedAvatarId = parameters["expectedAvatarObjectId"];
            if (expectedAvatarId != null
                && expectedAvatarId.Type == JTokenType.String
                && !string.IsNullOrWhiteSpace(expectedAvatarId.Value<string>())
                && !string.Equals(expectedAvatarId.Value<string>(), snapshot.AvatarObjectId, StringComparison.Ordinal))
            {
                throw new AtomicReferenceRenameException(
                    "Atomic reference rename avatar changed after preview.",
                    "target_changed");
            }
        }

        private static List<AnimatorController> ResolveAvatarControllers(Component descriptor)
        {
            var serialized = new SerializedObject(descriptor);
            var result = new List<AnimatorController>();
            foreach (var path in new[] { "baseAnimationLayers", "specialAnimationLayers" })
            {
                var layers = RequireArray(serialized, path, path);
                for (var index = 0; index < layers.arraySize; index++)
                {
                    var controllerProperty = layers.GetArrayElementAtIndex(index)
                        .FindPropertyRelative("animatorController");
                    if (controllerProperty == null
                        || controllerProperty.propertyType != SerializedPropertyType.ObjectReference)
                    {
                        throw new AtomicReferenceRenameException(
                            "The avatar animation-layer layout is unsupported.");
                    }
                    var runtimeController = controllerProperty.objectReferenceValue;
                    if (runtimeController == null)
                    {
                        continue;
                    }
                    if (!(runtimeController is AnimatorController controller))
                    {
                        throw new AtomicReferenceRenameException(
                            "Only direct animator controllers are supported by atomic rename.");
                    }
                    RequireMutableAsset(controller, "animator controller");
                    result.Add(controller);
                }
            }
            return result
                .GroupBy(controller => StableObjectId(controller, "animator controller"))
                .Select(group => group.First())
                .OrderBy(AssetPath, StringComparer.Ordinal)
                .ToList();
        }

        private static void CollectControllerObjectAssets(
            AnimatorController controller,
            ISet<AnimationClip> clips,
            ISet<AvatarMask> masks)
        {
            RequireMutableAsset(controller, "animator controller");
            foreach (var layer in controller.layers)
            {
                if (layer.avatarMask != null)
                {
                    masks.Add(layer.avatarMask);
                }
                if (layer.stateMachine == null)
                {
                    throw new AtomicReferenceRenameException(
                        "An animator controller layer has no state machine.");
                }
                CollectStateMachineMotions(layer.stateMachine, clips, new HashSet<int>());
            }
        }

        private static void CollectStateMachineMotions(
            AnimatorStateMachine stateMachine,
            ISet<AnimationClip> clips,
            ISet<int> visited)
        {
            if (!visited.Add(stateMachine.GetInstanceID()))
            {
                return;
            }
            foreach (var childState in stateMachine.states)
            {
                if (childState.state == null)
                {
                    throw new AtomicReferenceRenameException("An animator state is unresolved.");
                }
                CollectMotionClips(childState.state.motion, clips, new HashSet<int>());
            }
            foreach (var childMachine in stateMachine.stateMachines)
            {
                if (childMachine.stateMachine == null)
                {
                    throw new AtomicReferenceRenameException(
                        "A child animator state machine is unresolved.");
                }
                CollectStateMachineMotions(childMachine.stateMachine, clips, visited);
            }
        }

        private static void CollectMotionClips(Motion motion, ISet<AnimationClip> clips, ISet<int> visited)
        {
            if (motion == null)
            {
                return;
            }
            if (motion is AnimationClip clip)
            {
                clips.Add(clip);
                return;
            }
            if (!(motion is BlendTree tree) || !visited.Add(tree.GetInstanceID()))
            {
                return;
            }
            foreach (var child in tree.children)
            {
                CollectMotionClips(child.motion, clips, visited);
            }
        }

        private static bool ContainsBytes(byte[] haystack, byte[] needle)
        {
            if (needle.Length == 0 || haystack.Length < needle.Length)
            {
                return false;
            }
            for (var index = 0; index <= haystack.Length - needle.Length; index++)
            {
                var match = true;
                for (var offset = 0; offset < needle.Length; offset++)
                {
                    if (haystack[index + offset] == needle[offset])
                    {
                        continue;
                    }
                    match = false;
                    break;
                }
                if (match)
                {
                    return true;
                }
            }
            return false;
        }

        private static Component ResolveExactComponent(GameObject host, string typeName, string label)
        {
            var matches = host.GetComponents<Component>()
                .Where(component => component != null && component.GetType().FullName == typeName)
                .ToList();
            if (matches.Count != 1)
            {
                throw new AtomicReferenceRenameException(label + " is missing or ambiguous.");
            }
            return matches[0];
        }

        private static UnityEngine.Object RequireObjectReference(
            SerializedObject serialized,
            string path,
            string typeName,
            string label,
            bool bound)
        {
            var value = OptionalObjectReference(serialized, path, typeName, label);
            if (value == null)
            {
                throw new AtomicReferenceRenameException(label + " is missing.",
                    bound ? "target_changed" : "atomic_reference_rename_rejected");
            }
            return value;
        }

        private static UnityEngine.Object OptionalObjectReference(
            SerializedObject serialized,
            string path,
            string typeName,
            string label)
        {
            var property = serialized.FindProperty(path);
            if (property == null || property.propertyType != SerializedPropertyType.ObjectReference)
            {
                throw new AtomicReferenceRenameException(label + " layout is unsupported.");
            }
            var value = property.objectReferenceValue;
            if (value != null && value.GetType().FullName != typeName)
            {
                throw new AtomicReferenceRenameException(label + " type is unsupported.");
            }
            return value;
        }

        private static SerializedProperty RequireArray(
            SerializedObject serialized,
            string path,
            string label)
        {
            var property = serialized.FindProperty(path);
            if (property == null || !property.isArray)
            {
                throw new AtomicReferenceRenameException(label + " layout is unsupported.");
            }
            return property;
        }

        private static void RequireMutableAsset(UnityEngine.Object target, string label)
        {
            var path = AssetPath(target);
            if (!path.StartsWith("Assets/", StringComparison.Ordinal)
                || AssetDatabase.IsValidFolder(path))
            {
                throw new AtomicReferenceRenameException(
                    label + " must be a mutable asset under Assets/.");
            }
        }

        private static string AssetPath(UnityEngine.Object target)
        {
            var path = (AssetDatabase.GetAssetPath(target) ?? string.Empty).Replace('\\', '/');
            if (string.IsNullOrWhiteSpace(path))
            {
                throw new AtomicReferenceRenameException("A referenced asset path is unavailable.");
            }
            return path;
        }

        private static string StableObjectId(UnityEngine.Object target, string label)
        {
            if (target == null)
            {
                throw new AtomicReferenceRenameException(label + " is unavailable.");
            }
            var globalId = GlobalObjectId.GetGlobalObjectIdSlow(target);
            var id = globalId.ToString();
            if (!id.StartsWith("GlobalObjectId_V1-", StringComparison.Ordinal)
                || globalId.identifierType == 0)
            {
                throw new AtomicReferenceRenameException(label + " has no stable identity.");
            }
            return id;
        }

        private static string NormalizeScenePath(string value)
        {
            var normalized = value.Replace('\\', '/');
            var parts = normalized.Split('/');
            if (!normalized.StartsWith("Assets/", StringComparison.Ordinal)
                || !normalized.EndsWith(".unity", StringComparison.OrdinalIgnoreCase)
                || parts.Any(part => string.IsNullOrWhiteSpace(part) || part == "." || part == ".."))
            {
                throw new AtomicReferenceRenameException(
                    "scenePath must select a saved scene under Assets/.");
            }
            return normalized;
        }

        private static string NormalizeHierarchyPath(string value, string label)
        {
            var normalized = value.Trim(' ', '/');
            var parts = normalized.Split('/');
            if (normalized.Length == 0
                || normalized.Length > 512
                || normalized.IndexOf('\\') >= 0
                || parts.Any(part => string.IsNullOrWhiteSpace(part)
                    || part == "."
                    || part == ".."
                    || part.Length > 128
                    || part.Any(character => char.IsControl(character))))
            {
                throw new AtomicReferenceRenameException(label + " is invalid.");
            }
            return normalized;
        }

        private static string NormalizeObjectName(string value)
        {
            var normalized = value.Trim();
            if (normalized.Length == 0
                || normalized.Length > 128
                || normalized == "."
                || normalized == ".."
                || normalized.IndexOf('/') >= 0
                || normalized.IndexOf('\\') >= 0
                || normalized.Any(character => char.IsControl(character)))
            {
                throw new AtomicReferenceRenameException("newName is invalid.");
            }
            return normalized;
        }

        private static string NormalizeParameterName(string value, string label)
        {
            if (value.Length == 0
                || value.Length > 128
                || value.Any(character => !((character >= 'A' && character <= 'Z')
                    || (character >= 'a' && character <= 'z')
                    || (character >= '0' && character <= '9')
                    || character == '_'
                    || character == '.'
                    || character == '-')))
            {
                throw new AtomicReferenceRenameException(label + " is invalid.");
            }
            return value;
        }

        private static bool PathMatchesPrefix(string path, string prefix)
        {
            return path == prefix || path.StartsWith(prefix + "/", StringComparison.Ordinal);
        }

        private static string ReplacePathPrefix(string value, string before, string after)
        {
            return after + value.Substring(before.Length);
        }

        private static string ReadRequiredText(JObject source, string key, int maximum)
        {
            var token = source[key];
            if (token == null || token.Type != JTokenType.String)
            {
                throw new AtomicReferenceRenameException(key + " must be text.");
            }
            var value = token.Value<string>() ?? string.Empty;
            if (value.Length == 0
                || value.Length > maximum
                || value.Any(character => character < 32))
            {
                throw new AtomicReferenceRenameException(key + " is invalid.");
            }
            return value;
        }

        private static bool ReadStrictBoolean(JObject source, string key)
        {
            var token = source[key];
            if (token == null || token.Type != JTokenType.Boolean)
            {
                throw new AtomicReferenceRenameException(key + " must be a boolean.");
            }
            return token.Value<bool>();
        }

        private static object Failure(
            Exception exception,
            bool mutationStarted,
            bool restored)
        {
            if (!mutationStarted)
            {
                var reasonCode = (exception as AtomicReferenceRenameException)?.Reason;
                if (string.IsNullOrWhiteSpace(reasonCode))
                {
                    reasonCode = "atomic_reference_rename_rejected";
                }
                var message = SafeError(exception);
                var payload = new JObject
                {
                    ["status"] = "not_executed",
                    ["reason"] = reasonCode,
                    ["failureLayer"] = "unity_core",
                    ["failurePhase"] = "write_preflight",
                    ["toolRoutingStarted"] = true,
                    ["mutationStarted"] = false,
                    ["committed"] = false,
                    ["retryable"] = false,
                    ["checkpointRecoveryRequired"] = false,
                    ["temporaryCleanupRequired"] = false,
                    ["what"] = "Atomic reference rename did not execute.",
                    ["why"] = message,
                    ["next"] = new JObject
                    {
                        ["action"] = "follow_instruction",
                        ["instruction"] = reasonCode == "target_changed"
                            ? "Re-read the current target state and preview again before deciding whether to apply."
                            : "Inspect the reported precondition error and correct the rename request before retrying."
                    }
                };
                return VRCForgeToolResult.FailedWithCode(reasonCode, message, payload);
            }
            return VRCForgeToolResult.Failed(
                restored
                    ? "Atomic reference rename failed after restoring the backed-up assets."
                    : "Atomic reference rename failed; checkpoint restore is required.",
                new
                {
                    schema = ResultSchema,
                    mutationStarted = true,
                    restored,
                    cleanupVerified = restored,
                    cleanupRequired = !restored,
                    checkpointRestoreRequired = !restored,
                    status = restored ? "rolled_back" : "partial",
                    detail = SafeError(exception)
                });
        }

        private static string SafeError(Exception exception)
        {
            var message = exception?.Message ?? "Atomic reference rename failed.";
            message = message.Replace(CurrentProjectPath(), "<project>");
            return message.Length <= 1024 ? message : message.Substring(0, 1024);
        }

        private static string CurrentProjectPath()
        {
            return Path.GetFullPath(
                Directory.GetParent(Application.dataPath)?.FullName ?? string.Empty)
                .TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar);
        }

        private sealed class ScanContext
        {
            internal readonly RenameSnapshot Snapshot;
            internal readonly List<RenameReference> References = new List<RenameReference>();

            internal ScanContext(RenameSnapshot snapshot)
            {
                Snapshot = snapshot;
            }

            internal void AddReference(
                string kind,
                string assetPath,
                UnityEngine.Object owner,
                string propertyPath,
                string before,
                string after,
                Action apply)
            {
                if (References.Count >= MaxReferences)
                {
                    throw new AtomicReferenceRenameException(
                        "The atomic reference rename mutation set exceeds its fixed bound.");
                }
                if (!assetPath.StartsWith("Assets/", StringComparison.Ordinal))
                {
                    throw new AtomicReferenceRenameException(
                        "A reference target is outside mutable project assets.");
                }
                References.Add(new RenameReference
                {
                    Kind = kind,
                    AssetPath = assetPath,
                    Owner = owner,
                    ObjectId = StableObjectId(owner, "atomic rename reference owner"),
                    PropertyPath = propertyPath,
                    Before = before,
                    After = after,
                    Apply = apply
                });
            }
        }

        private sealed class RenameRequest
        {
            internal string OperationKind = string.Empty;
            internal string ScenePath = string.Empty;
            internal string AvatarPath = string.Empty;
            internal string TargetObjectPath = string.Empty;
            internal JObject PreviewInstances;
            internal string PreviewTargetObjectId;
            internal string PreviewDefinitionAssetGuid;
            internal string NewName = string.Empty;
            internal string OldName = string.Empty;
            internal string OldParameterName = string.Empty;
            internal string NewParameterName = string.Empty;
            internal string TargetBefore = string.Empty;
            internal string TargetAfter = string.Empty;

            internal RenameRequest Reverse()
            {
                if (OperationKind == ObjectOperation)
                {
                    return new RenameRequest
                    {
                        OperationKind = ObjectOperation,
                        ScenePath = ScenePath,
                        AvatarPath = AvatarPath,
                        TargetObjectPath = TargetAfter,
                        OldName = NewName,
                        NewName = OldName,
                        TargetBefore = TargetAfter,
                        TargetAfter = TargetBefore
                    };
                }
                return new RenameRequest
                {
                    OperationKind = ParameterOperation,
                    ScenePath = ScenePath,
                    AvatarPath = AvatarPath,
                    OldParameterName = NewParameterName,
                    NewParameterName = OldParameterName,
                    TargetBefore = TargetAfter,
                    TargetAfter = TargetBefore
                };
            }
        }

        private sealed class RenameSnapshot
        {
            internal RenameRequest Request;
            internal SavedSceneSnapshot Scene;
            internal bool DirtyBefore;
            internal GameObject Avatar;
            internal Component Descriptor;
            internal GameObject TargetObject;
            internal string AvatarObjectId = string.Empty;
            internal JObject Target = new JObject();
            internal int ObjectCount;
            internal readonly List<RenameAssetReceipt> Assets = new List<RenameAssetReceipt>();
            internal readonly List<RenameReference> References = new List<RenameReference>();
            internal readonly List<string> UnhandledFiles = new List<string>();

            internal JObject BuildPreviewPayload()
            {
                return new JObject
                {
                    ["schema"] = ResultSchema,
                    ["ok"] = true,
                    ["preview"] = true,
                    ["verified"] = true,
                    ["changed"] = false,
                    ["saved"] = false,
                    ["mutationCount"] = 0,
                    ["projectPath"] = CurrentProjectPath(),
                    ["operation"] = BuildOperationPayload(),
                    ["scene"] = BuildScenePayload(),
                    ["avatar"] = BuildAvatarPayload(),
                    ["target"] = Target.DeepClone(),
                    ["scan"] = BuildScanPayload(),
                    ["assets"] = BuildAssetsPayload(),
                    ["references"] = BuildReferencesPayload(),
                    ["unhandledFileCount"] = UnhandledFiles.Count,
                    ["unhandledFiles"] = new JArray(UnhandledFiles.Take(MaxUnhandledPreviewFiles))
                };
            }

            internal JObject BuildCanonicalReadback()
            {
                return new JObject
                {
                    ["operation"] = BuildOperationPayload(),
                    ["scene"] = BuildScenePayload(),
                    ["avatar"] = BuildAvatarPayload(),
                    ["target"] = Target.DeepClone(),
                    ["scan"] = BuildScanPayload(),
                    ["assets"] = BuildAssetsPayload(),
                    ["references"] = BuildReferencesPayload(),
                    ["unhandledFileCount"] = UnhandledFiles.Count,
                    ["unhandledFiles"] = new JArray(UnhandledFiles.Take(MaxUnhandledPreviewFiles))
                };
            }

            internal JObject BuildOperationPayload()
            {
                return new JObject
                {
                    ["kind"] = Request.OperationKind,
                    ["before"] = Request.TargetBefore,
                    ["after"] = Request.TargetAfter
                };
            }

            internal JObject BuildScenePayload()
            {
                return new JObject
                {
                    ["path"] = Scene.Path,
                    ["guid"] = Scene.Guid,
                    ["handle"] = Scene.Handle,
                    ["dirtyBefore"] = DirtyBefore,
                    ["dirtyAfter"] = Scene.Scene.isDirty
                };
            }

            internal JObject BuildAvatarPayload()
            {
                return new JObject
                {
                    ["path"] = Request.AvatarPath,
                    ["objectId"] = AvatarObjectId,
                    ["descriptorType"] = DescriptorType
                };
            }

            internal JObject BuildScanPayload()
            {
                return new JObject
                {
                    ["objectCount"] = ObjectCount,
                    ["assetCount"] = Assets.Count,
                    ["knownReferenceCount"] = References.Count,
                    ["unknownReferenceCount"] = UnhandledFiles.Count,
                    ["unresolvedReferenceCount"] = 0,
                    ["unhandledFileCount"] = UnhandledFiles.Count,
                    ["unhandledFiles"] = new JArray(UnhandledFiles.Take(MaxUnhandledPreviewFiles))
                };
            }

            internal JArray BuildAssetsPayload()
            {
                return new JArray(Assets.Select(asset => asset.ToPayload()));
            }

            internal JArray BuildReferencesPayload()
            {
                return new JArray(References.Select(reference => reference.ToPayload()));
            }
        }

        private sealed class RenameReference
        {
            internal string Kind = string.Empty;
            internal string AssetPath = string.Empty;
            internal UnityEngine.Object Owner;
            internal string ObjectId = string.Empty;
            internal string PropertyPath = string.Empty;
            internal string Before = string.Empty;
            internal string After = string.Empty;
            internal Action Apply;

            internal JObject ToPayload()
            {
                return new JObject
                {
                    ["kind"] = Kind,
                    ["assetPath"] = AssetPath,
                    ["objectId"] = ObjectId,
                    ["propertyPath"] = PropertyPath,
                    ["before"] = Before,
                    ["after"] = After
                };
            }

            internal static int Compare(RenameReference left, RenameReference right)
            {
                var result = string.CompareOrdinal(left.AssetPath, right.AssetPath);
                if (result != 0) return result;
                result = string.CompareOrdinal(left.ObjectId, right.ObjectId);
                if (result != 0) return result;
                result = string.CompareOrdinal(left.PropertyPath, right.PropertyPath);
                return result != 0 ? result : string.CompareOrdinal(left.Kind, right.Kind);
            }
        }

        private sealed class RenameAssetReceipt
        {
            internal string AssetPath = string.Empty;
            internal string AssetGuid = string.Empty;
            internal int MutationCount;

            internal JObject ToPayload()
            {
                return new JObject
                {
                    ["assetPath"] = AssetPath,
                    ["assetGuid"] = AssetGuid,
                    ["mutationCount"] = MutationCount
                };
            }

            internal static int Compare(RenameAssetReceipt left, RenameAssetReceipt right)
            {
                var result = string.CompareOrdinal(left.AssetPath, right.AssetPath);
                return result != 0 ? result : string.CompareOrdinal(left.AssetGuid, right.AssetGuid);
            }
        }

        private sealed class AssetBackup
        {
            internal string AssetPath = string.Empty;
            internal byte[] FileBytes;
            internal byte[] MetaBytes;
        }

        private sealed class AtomicReferenceRenameException : Exception
        {
            internal string Reason { get; }

            internal AtomicReferenceRenameException(
                string message,
                string reason = "atomic_reference_rename_rejected") : base(message)
            {
                Reason = reason;
            }
        }
    }
}
