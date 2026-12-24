using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.Animations;
using UnityEngine;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    internal static partial class AvatarCommandDescriptions
    {
        internal const string EnsureExpressionParameter = "Create or update an avatar VRCExpressionParameters entry (Bool/Int/Float), creating the parameters asset if missing. Supports preview.";
        internal const string EnsureExpressionMenuControl = "Create an avatar expression menu control under a menu path, creating root/submenus when needed. Supports Toggle/SubMenu and preview.";
        internal const string EnsureAnimatorState = "When to use: through approval ensure a state and optional parameter transition on controllerPath or Avatar FX. When NOT to use: editing several controllers. Negative example: use scan_fx_animator to inspect states.";
    }

    internal static class AnimatorControllerAssets
    {
        internal static AnimatorController Resolve(Component descriptor, string path)
        {
            if (path.Length == 0) return AvatarServices.FxController(descriptor);
            return AssetDatabase.LoadAssetAtPath<AnimatorController>(path)
                ?? throw new InvalidOperationException("AnimatorController not found: " + path);
        }

        internal static AnimatorControllerParameterType ParseAnimatorParameterType(string value)
        {
            if (Enum.TryParse(value, true, out AnimatorControllerParameterType parsed))
            {
                return parsed;
            }
            return AnimatorControllerParameterType.Int;
        }

        internal static AnimatorConditionMode ParseConditionMode(string value)
        {
            if (Enum.TryParse(value, true, out AnimatorConditionMode parsed))
            {
                return parsed;
            }
            return AnimatorConditionMode.Equals;
        }

        internal static string[] CheckpointAssetPaths(IEnumerable<string> paths)
        {
            return (paths ?? Enumerable.Empty<string>())
                .Select(path => (path ?? string.Empty).Trim())
                .Where(path => path.Length > 0)
                .Distinct(StringComparer.OrdinalIgnoreCase)
                .OrderBy(path => path, StringComparer.Ordinal)
                .ToArray();
        }

        internal static void RequireExpectedCheckpointAssetPaths(string[] actual, string[] expected)
        {
            if (expected == null)
            {
                return;
            }

            if (actual == null
                || actual.Length != expected.Length
                || !actual.SequenceEqual(expected, StringComparer.Ordinal))
            {
                throw new InvalidOperationException(
                    "The planned checkpointAssetPaths no longer match the approved preview.");
            }
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_ensure_animator_state",
        PreviewMode = VRCForgePreviewMode.Explicit,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = AvatarCommandDescriptions.EnsureAnimatorState
    )]
    public static class EnsureAnimatorStateTool
    {
        public class Parameters
        {
            [VRCForgeInput("Avatar hierarchy path used only without controllerPath.", IsRequired = false)] public string avatarPath { get; set; } = "";
            [VRCForgeInput("Exact AnimatorController asset path, independent of any Avatar.", IsRequired = false)] public string controllerPath { get; set; } = "";
            [VRCForgeInput("Animator layer name.", IsRequired = true)] public string layerName { get; set; } = "";
            [VRCForgeInput("Animator state name.", IsRequired = false)] public string stateName { get; set; } = "State";
            [VRCForgeInput("Optional Animator parameter name.", IsRequired = false)] public string parameterName { get; set; } = "";
            [VRCForgeInput("Animator parameter type.", IsRequired = false)] public string parameterType { get; set; } = "Int";
            [VRCForgeInput("Animator condition mode.", IsRequired = false)] public string conditionMode { get; set; } = "Equals";
            [VRCForgeInput("Animator condition threshold.", IsRequired = false)] public float? threshold { get; set; } = 0f;
            [VRCForgeInput("Explicit Write Defaults setting. Omit to preserve an existing state or infer the convention for a new state.", IsRequired = false)] public bool? writeDefaults { get; set; }
            [VRCForgeInput("Optional: use an existing Float parameter as normalized motion time.", IsRequired = false)] public bool? timeParameterActive { get; set; }
            [VRCForgeInput("Optional existing Float Animator parameter used as normalized motion time.", IsRequired = false)] public string timeParameter { get; set; } = "";
            [VRCForgeInput("Return a non-mutating preview.", IsRequired = false)] public bool? preview { get; set; } = false;
            [VRCForgeInput("Asset directory for a newly created FX controller.", IsRequired = false)] public string assetDir { get; set; } = "";
            [VRCForgeInput("Exact checkpointAssetPaths returned by the approved preview.", IsRequired = false)] public string[] expectedCheckpointAssetPaths { get; set; } = Array.Empty<string>();
        }

        public static object HandleCommand(JObject @params)
        {
            var receipts = new List<AnimatorTransactionReceipt>();
            var transactionHandle = "";
            var recovery = new WriteAnimationCurveTool.AssetEditRecovery();
            var mutationStarted = false;
            try
            {
                @params = @params ?? new JObject();
                var avatarPath = @params["avatarPath"]?.ToString() ?? "";
                var layerName = (@params["layerName"]?.ToString() ?? "").Trim();
                var stateName = (@params["stateName"]?.ToString() ?? "State").Trim();
                var parameterName = (@params["parameterName"]?.ToString() ?? "").Trim();
                var parameterType = AnimatorControllerAssets.ParseAnimatorParameterType(@params["parameterType"]?.ToString() ?? "Int");
                var conditionMode = AnimatorControllerAssets.ParseConditionMode(@params["conditionMode"]?.ToString() ?? "Equals");
                var threshold = @params["threshold"]?.Value<float?>() ?? 0f;
                var requestedWriteDefaults = @params["writeDefaults"]?.Value<bool?>();
                var timeParameterActive = @params["timeParameterActive"]?.Value<bool?>();
                var timeParameter = (@params["timeParameter"]?.ToString() ?? "").Trim();
                var preview = @params["preview"]?.Value<bool?>() ?? false;
                var expectedCheckpointAssetPaths = @params["expectedCheckpointAssetPaths"]?.ToObject<string[]>();
                if (string.IsNullOrWhiteSpace(layerName)) return VRCForgeToolResult.Failed("layerName is required.");
                if (string.IsNullOrWhiteSpace(stateName)) return VRCForgeToolResult.Failed("stateName is required.");
                var explicitPath = AvatarPrimitiveCrudCore.NormalizeAssetPath((string)@params["controllerPath"]);
                if (parameterName.Length == 0 && explicitPath.Length == 0)
                    return VRCForgeToolResult.Failed("parameterName is required for the Avatar FX workflow.");
                var descriptor = explicitPath.Length == 0 ? AvatarServices.ResolveDescriptor(avatarPath) : null;
                var controller = AnimatorControllerAssets.Resolve(descriptor, explicitPath);
                var owner = descriptor != null ? descriptor.name : controller.name;
                var assetDir = AvatarPrimitiveCrudCore.NormalizeAssetDir((string)@params["assetDir"], owner, GeneratedAssetPaths.Controllers);
                var animationAssetDir = AvatarPrimitiveCrudCore.NormalizeAssetDir((string)@params["assetDir"], owner, GeneratedAssetPaths.Animations);
                ValidateTargetIdentity(controller, layerName, stateName, parameterName, parameterType);
                var existingLayer = controller?.layers.SingleOrDefault(layer => string.Equals(layer.name, layerName, StringComparison.Ordinal));
                var layerExists = existingLayer != null;
                var existingState = layerExists ? FindState(existingLayer.stateMachine, stateName) : null;
                var writeDefaults = AnimatorWriteDefaults.Resolve(controller, existingLayer, requestedWriteDefaults, existingState, descriptor);
                if (!writeDefaults && existingState != null && existingState.writeDefaultValues && existingState.motion != null)
                    AnimatorWriteDefaults.RequireUsableMotion(stateName, writeDefaults, AnimatorWriteDefaults.HasEmptyMotion(existingState.motion));
                if (timeParameterActive == true && timeParameter.Length == 0 && existingState == null)
                    throw new InvalidOperationException("timeParameter is required when timeParameterActive is true for a new state.");
                var effectiveTimeParameter = timeParameter.Length > 0 ? timeParameter : (existingState?.timeParameter ?? "");
                if (timeParameter.Length > 0 || timeParameterActive == true)
                {
                    if (effectiveTimeParameter.Length == 0)
                        throw new InvalidOperationException("timeParameter is required when timeParameterActive is true.");
                    var requestedParameter = controller?.parameters?.SingleOrDefault(item => item.name == effectiveTimeParameter);
                    var willCreateFloatParameter = requestedParameter == null
                        && string.Equals(effectiveTimeParameter, parameterName, StringComparison.Ordinal)
                        && parameterType == AnimatorControllerParameterType.Float;
                    if (!willCreateFloatParameter && (requestedParameter == null || requestedParameter.type != AnimatorControllerParameterType.Float))
                        throw new InvalidOperationException("timeParameter must reference an existing Float Animator parameter.");
                }
                var stateExists = existingState != null;
                var plannedControllerPath = controller != null ? AssetDatabase.GetAssetPath(controller)
                    : GeneratedAssetPaths.UniqueAssetPath($"{assetDir}/{AvatarPrimitiveCrudCore.Sanitize(owner, "Avatar")}_FX.controller");
                var clipPath = existingState?.motion != null ? AssetDatabase.GetAssetPath(existingState.motion)
                    : GeneratedAssetPaths.UniqueAssetPath($"{animationAssetDir}/{AvatarPrimitiveCrudCore.Sanitize(owner, "Avatar")}_{AvatarPrimitiveCrudCore.Sanitize(layerName, "Layer")}_{AvatarPrimitiveCrudCore.Sanitize(stateName, "State")}.anim");
                var plan = new
                {
                    action = "ensure_animator_state",
                    avatarPath = descriptor != null ? AvatarPrimitiveCrudCore.GetTransformPath(descriptor.transform) : "",
                    avatarName = descriptor != null ? descriptor.name : "",
                    layerName,
                    stateName,
                    parameterName,
                    parameterType = parameterType.ToString(),
                    conditionMode = conditionMode.ToString(),
                    threshold,
                    writeDefaults,
                    timeParameterActive,
                    timeParameter,
                    willCreateFxController = controller == null,
                    willCreateLayer = !layerExists,
                    willCreateState = !stateExists,
                    assetDir,
                    animationAssetDir,
                    controllerPath = plannedControllerPath,
                    clipPath,
                    checkpointAssetPaths = AnimatorControllerAssets.CheckpointAssetPaths(
                        new[]
                        {
                            plannedControllerPath,
                            existingState?.motion == null ? clipPath : null,
                            controller == null ? descriptor.gameObject.scene.path : null
                        })
                };
                if (preview)
                {
                    return VRCForgeToolResult.Completed($"Preview: would ensure animator state '{stateName}'.", new { ok = true, preview = true, plan });
                }
                AnimatorControllerAssets.RequireExpectedCheckpointAssetPaths(
                    plan.checkpointAssetPaths, expectedCheckpointAssetPaths);

                var controllerWasMissing = controller == null;
                ulong descriptorId = 0;
                var sceneGuid = "";
                if (controller != null && AssetDatabase.LoadAllAssetsAtPath(plannedControllerPath).Any(EditorUtility.IsDirty))
                    throw new InvalidOperationException("Save the existing FX controller edits before ensuring an animator state.");
                if (controllerWasMissing)
                {
                    var scene = descriptor.gameObject.scene;
                    if (!scene.IsValid() || !scene.isLoaded)
                        throw new InvalidOperationException("Assigning a new FX controller requires a loaded Avatar scene.");
                    AvatarServices.EnsureValidFxReference(descriptor);
                    descriptorId = GlobalObjectId.GetGlobalObjectIdSlow(descriptor).targetObjectId;
                    sceneGuid = string.IsNullOrEmpty(scene.path)
                        ? "untitled:" + scene.handle
                        : (AssetDatabase.AssetPathToGUID(scene.path) ?? "");
                }
                recovery.Capture(plannedControllerPath);
                if (existingState?.motion == null) recovery.Capture(clipPath);
                var controllerReceipt = new AnimatorTransactionReceipt
                {
                    Asset = controller != null ? AssetDatabase.GetAssetPath(controller) : "fx_controller",
                    Before = DescribeAnimatorState(controller, layerName, stateName, parameterName)
                };
                receipts.Add(controllerReceipt);
                AnimatorTransactionReceipt descriptorReceipt = null;
                if (controllerWasMissing)
                {
                    descriptorReceipt = new AnimatorTransactionReceipt
                    {
                        Asset = "avatar_descriptor.fxController",
                        Before = new { assetPath = "" }
                    };
                    receipts.Add(descriptorReceipt);
                }
                recovery.Begin();
                if (controllerWasMissing) Undo.RegisterCompleteObjectUndo(descriptor, "Assign new FX controller");
                else Undo.RegisterCompleteObjectUndo(AssetDatabase.LoadAllAssetsAtPath(plannedControllerPath), "Ensure animator state");
                mutationStarted = true;
                if (controllerWasMissing) controller = AvatarServices.EnsureFxController(descriptor, assetDir, plannedControllerPath);
                var controllerPath = AssetDatabase.GetAssetPath(controller);
                var controllerGuid = AssetDatabase.AssetPathToGUID(controllerPath);
                transactionHandle = controllerPath;
                controllerReceipt.Asset = controllerPath;
                if (descriptorReceipt != null)
                {
                    descriptorReceipt.After = new { assetPath = controllerPath };
                    descriptorReceipt.Status = "succeeded";
                }
                Undo.RegisterCompleteObjectUndo(controller, "Ensure animator state");
                var parameterCreated = parameterName.Length > 0 && EnsureControllerParameter(controller, parameterName, parameterType);
                var layer = EnsureLayer(controller, layerName);
                var state = FindState(layer.stateMachine, stateName);
                var stateCreated = false;
                AnimatorTransactionReceipt clipReceipt = null;
                if (state == null)
                {
                    state = layer.stateMachine.AddState(stateName);
                    stateCreated = true;
                }
                if (stateCreated || requestedWriteDefaults.HasValue) state.writeDefaultValues = writeDefaults;
                if (timeParameter.Length > 0) state.timeParameter = timeParameter;
                if (timeParameterActive.HasValue) state.timeParameterActive = timeParameterActive.Value;
                if (state.timeParameterActive && string.IsNullOrWhiteSpace(state.timeParameter))
                    throw new InvalidOperationException("timeParameter is required when timeParameterActive is true.");
                if (state.motion == null)
                {
                    clipReceipt = new AnimatorTransactionReceipt
                    {
                        Asset = "animation_clip",
                        Before = new { exists = false }
                    };
                    receipts.Add(clipReceipt);
                    var clip = CreateStateClip(animationAssetDir, clipPath, writeDefaults);
                    state.motion = clip;
                    clipReceipt.Asset = AssetDatabase.GetAssetPath(clip);
                }
                var transitionCreated = parameterName.Length > 0 && EnsureAnyStateTransition(layer.stateMachine, state, parameterName, conditionMode, threshold);
                EditorUtility.SetDirty(controller);
                EditorUtility.SetDirty(layer.stateMachine);
                EditorUtility.SetDirty(state);
                var expected = ManageFxAnimatorTool.DescribeForBatch(controller);
                AssetDatabase.SaveAssetIfDirty(controller);
                if (clipReceipt != null)
                {
                    var createdClip = AssetDatabase.LoadAssetAtPath<AnimationClip>(clipReceipt.Asset)
                        ?? throw new InvalidOperationException("Created animation clip disappeared before save.");
                    AssetDatabase.SaveAssetIfDirty(createdClip);
                    AssetDatabase.ImportAsset(clipReceipt.Asset, ImportAssetOptions.ForceSynchronousImport | ImportAssetOptions.ForceUpdate);
                }
                if (AssetDatabase.LoadAllAssetsAtPath(controllerPath).Any(EditorUtility.IsDirty))
                    throw new InvalidOperationException("FX controller remained dirty after save.");
                if (controllerWasMissing)
                {
                    Undo.FlushUndoRecordObjects();
                    UnityEditor.SceneManagement.EditorSceneManager.MarkSceneDirty(descriptor.gameObject.scene);
                }
                AssetDatabase.ImportAsset(controllerPath, ImportAssetOptions.ForceSynchronousImport | ImportAssetOptions.ForceUpdate);
                var readbackController = AssetDatabase.LoadAssetAtPath<AnimatorController>(controllerPath);
                if (readbackController == null)
                {
                    throw new InvalidOperationException($"FX controller readback failed: {controllerPath}");
                }
                if (!JToken.DeepEquals(expected, ManageFxAnimatorTool.DescribeForBatch(readbackController)))
                    throw new InvalidOperationException("FX controller persisted state/transition/parameter readback differs from the applied plan.");
                if (controllerWasMissing && AvatarServices.FxController(descriptor) != readbackController)
                    throw new InvalidOperationException("Avatar FX controller assignment readback failed.");
                var evidence = SceneObjectCopyCore.ReadStableAssetEvidence(controllerPath, "Ensure animator persisted readback");
                if (evidence.Guid != controllerGuid) throw new InvalidOperationException("FX controller GUID changed during save.");
                object sceneReadback = null;
                if (controllerWasMissing)
                {
                    if (!AssetDatabase.TryGetGUIDAndLocalFileIdentifier(readbackController, out string referenceGuid, out long referenceFileId))
                        throw new InvalidOperationException("FX controller has no stable serialized reference.");
                    var scene = descriptor.gameObject.scene;
                    var liveSceneGuid = string.IsNullOrEmpty(scene.path) ? "untitled:" + scene.handle : (AssetDatabase.AssetPathToGUID(scene.path) ?? "");
                    sceneReadback = new { path = scene.path, assetGuid = liveSceneGuid, inMemory = true, sceneSaved = false,
                        descriptorId, referenceGuid, referenceFileId };
                }
                controllerReceipt.After = DescribeAnimatorState(readbackController, layerName, stateName, parameterName);
                controllerReceipt.Status = "succeeded";
                if (clipReceipt != null)
                {
                    var readbackClip = AssetDatabase.LoadAssetAtPath<AnimationClip>(clipReceipt.Asset);
                    clipReceipt.After = readbackClip == null
                        ? (object)new { exists = false }
                        : new { exists = true, assetPath = clipReceipt.Asset, name = readbackClip.name };
                    clipReceipt.Status = readbackClip != null ? "succeeded" : "failed";
                    if (readbackClip == null) throw new InvalidOperationException("Animation clip readback failed.");
                    AnimatorWriteDefaults.RequireUsableMotion(stateName, writeDefaults, readbackClip.empty);
                    SceneObjectCopyCore.ReadStableAssetEvidence(clipReceipt.Asset, "Ensure animator clip readback");
                }
                recovery.Complete();
                var animMessage = controllerWasMissing
                    ? $"Ensured animator state '{stateName}'（{SceneObjectCopyCore.SceneNotSavedNotice}）."
                    : $"Ensured animator state '{stateName}'.";
                return VRCForgeToolResult.Completed(animMessage, new
                {
                    ok = true,
                    sceneSaved = false,
                    inMemoryReadback = controllerWasMissing,
                    readbackVerified = true,
                    persistedReadback = !controllerWasMissing,
                    persistenceState = controllerWasMissing ? "in_memory" : "persisted",
                    sceneSaveNotice = controllerWasMissing ? SceneObjectCopyCore.SceneNotSavedNotice : string.Empty,
                    verified = true,
                    committed = true,
                    commitState = "committed",
                    readback = new { controllerPath, assetGuid = evidence.Guid, fileDigest = evidence.File.Digest, scene = sceneReadback },
                    preview = false,
                    action = "ensure_animator_state",
                    controllerPath, fxControllerPath = controllerPath,
                    layerName,
                    stateName,
                    parameterName,
                    parameterType = parameterType.ToString(),
                    parameterCreated,
                    stateCreated,
                    transitionCreated,
                    writeDefaults,
                    transaction = BuildAnimatorTransaction(receipts, transactionHandle)
                });
            }
            catch (Exception ex)
            {
                var restored = mutationStarted && recovery.Restore();
                if (restored)
                    foreach (var receipt in receipts) receipt.RolledBack = true;
                var failed = receipts.FirstOrDefault(item => item.Status == "not_attempted");
                if (failed != null)
                {
                    failed.Status = "failed";
                    failed.Error = ex.Message;
                }
                return VRCForgeToolResult.FailedWithException($"Ensure animator state failed: {ex.Message}\n{ex.StackTrace}",
                    ex,
                    new { mutationStarted, committed = false, restored,
                        commitState = !mutationStarted ? "not_started" : restored ? "rolled_back" : "unknown",
                        checkpointRecoveryRequired = mutationStarted && !restored,
                        transaction = BuildAnimatorTransaction(receipts, transactionHandle) });
            }
        }

        private static object DescribeAnimatorState(AnimatorController controller, string layerName, string stateName, string parameterName)
        {
            if (controller == null)
            {
                return new { exists = false };
            }
            var layer = controller.layers.FirstOrDefault(item => item.name == layerName);
            var state = layer != null ? FindState(layer.stateMachine, stateName) : null;
            var parameter = controller.parameters.FirstOrDefault(item => item.name == parameterName);
            return new
            {
                exists = true,
                assetPath = AssetDatabase.GetAssetPath(controller),
                parameter = parameter == null ? null : new { parameter.name, type = parameter.type.ToString() },
                layer = layer == null ? null : new { layer.name, layer.defaultWeight },
                state = state == null ? null : new
                {
                    state.name,
                    state.writeDefaultValues,
                    state.timeParameterActive,
                    state.timeParameter,
                    motionPath = AssetDatabase.GetAssetPath(state.motion)
                }
            };
        }

        private static object BuildAnimatorTransaction(List<AnimatorTransactionReceipt> receipts, string transactionHandle)
        {
            var transactionItems = receipts
                .Where(item => item.Status != "not_attempted")
                .Select(item => new
                {
                    asset = item.Asset,
                    before = item.Before,
                    after = item.After,
                    status = item.Status,
                    error = item.Error,
                    rolled_back = item.RolledBack
                })
                .ToList();
            return new
            {
                assets_touched = transactionItems.Count,
                items = transactionItems.Take(20).ToArray(),
                handle = transactionHandle
            };
        }

        private sealed class AnimatorTransactionReceipt
        {
            public string Asset = "";
            public object Before;
            public object After;
            public string Status = "not_attempted";
            public string Error = "";
            public bool RolledBack = false;
        }

        private static bool EnsureControllerParameter(AnimatorController controller, string parameterName, AnimatorControllerParameterType parameterType)
        {
            var matches = controller.parameters.Where(parameter => parameter.name == parameterName).ToArray();
            if (matches.Length > 1) throw new InvalidOperationException($"Animator parameter '{parameterName}' is ambiguous.");
            var existing = matches.SingleOrDefault();
            if (existing != null)
            {
                if (existing.type != parameterType)
                {
                    throw new InvalidOperationException($"Animator parameter '{parameterName}' already exists as {existing.type}, not {parameterType}.");
                }
                return false;
            }
            controller.AddParameter(parameterName, parameterType);
            return true;
        }

        private static AnimatorControllerLayer EnsureLayer(AnimatorController controller, string layerName)
        {
            var matches = controller.layers.Where(layer => layer.name == layerName).ToArray();
            if (matches.Length > 1) throw new InvalidOperationException($"Animator layer '{layerName}' is ambiguous.");
            var existing = matches.SingleOrDefault();
            if (existing != null)
            {
                return existing;
            }
            controller.AddLayer(layerName);
            var layers = controller.layers;
            var layer = layers[layers.Length - 1];
            layer.defaultWeight = 1f;
            controller.layers = layers;
            return layer;
        }

        private static AnimatorState FindState(AnimatorStateMachine machine, string stateName)
        {
            var matches = new List<AnimatorState>();
            var pending = new Stack<AnimatorStateMachine>();
            var visited = new HashSet<AnimatorStateMachine>();
            if (machine != null) pending.Push(machine);
            while (pending.Count > 0)
            {
                var current = pending.Pop();
                if (!visited.Add(current)) continue;
                foreach (var child in current.states)
                    if (child.state != null && string.Equals(child.state.name, stateName, StringComparison.Ordinal))
                        matches.Add(child.state);
                foreach (var sub in current.stateMachines)
                    if (sub.stateMachine != null) pending.Push(sub.stateMachine);
            }
            if (matches.Count > 1) throw new InvalidOperationException($"Animator state '{stateName}' is ambiguous in this layer.");
            return matches.SingleOrDefault();
        }

        private static void ValidateTargetIdentity(AnimatorController controller, string layerName, string stateName, string parameterName, AnimatorControllerParameterType parameterType)
        {
            if (controller == null) return;
            var parameters = controller.parameters.Where(item => item.name == parameterName).ToArray();
            if (parameters.Length > 1) throw new InvalidOperationException($"Animator parameter '{parameterName}' is ambiguous.");
            if (parameters.Length == 1 && parameters[0].type != parameterType)
                throw new InvalidOperationException($"Animator parameter '{parameterName}' already exists as {parameters[0].type}, not {parameterType}.");
            var layers = controller.layers.Where(item => item.name == layerName).ToArray();
            if (layers.Length > 1) throw new InvalidOperationException($"Animator layer '{layerName}' is ambiguous.");
            if (layers.Length == 1) FindState(layers[0].stateMachine, stateName);
        }

        private static bool EnsureAnyStateTransition(AnimatorStateMachine machine, AnimatorState state, string parameterName, AnimatorConditionMode conditionMode, float threshold)
        {
            foreach (var transition in machine.anyStateTransitions ?? Array.Empty<AnimatorStateTransition>())
            {
                if (transition?.destinationState != state || transition.conditions == null)
                {
                    continue;
                }
                if (transition.conditions.Length == 1 && transition.conditions.Any(condition =>
                    condition.mode == conditionMode
                    && string.Equals(condition.parameter, parameterName, StringComparison.Ordinal)
                    && Mathf.Approximately(condition.threshold, threshold)))
                {
                    return false;
                }
            }
            var created = machine.AddAnyStateTransition(state);
            created.hasExitTime = false;
            created.exitTime = 0f;
            created.duration = 0f;
            created.canTransitionToSelf = false;
            created.AddCondition(conditionMode, threshold, parameterName);
            return true;
        }

        private static AnimationClip CreateStateClip(string assetDir, string path, bool writeDefaults)
        {
            AvatarPrimitiveCrudCore.EnsureAssetFolder(assetDir);
            var clip = new AnimationClip { name = Path.GetFileNameWithoutExtension(path) };
            if (!writeDefaults) WriteAnimationCurveTool.AddTimingCurve(clip);
            AssetDatabase.CreateAsset(clip, path);
            Undo.RegisterCreatedObjectUndo(clip, "Create animator state clip");
            return clip;
        }
    }

    internal static class AnimatorWriteDefaults
    {
        internal static bool Resolve(AnimatorController controller, AnimatorControllerLayer targetLayer, bool? requested,
            AnimatorState existing = null, Component avatar = null)
        {
            if (requested.HasValue) return requested.Value;
            if (existing != null) return existing.writeDefaultValues;

            return ResolveNew(targetLayer?.name, targetLayer?.blendingMode == AnimatorLayerBlendingMode.Additive,
                OrdinaryValues(targetLayer), (controller?.layers ?? Array.Empty<AnimatorControllerLayer>()).SelectMany(OrdinaryValues),
                GetAvatarOrdinaryValues(avatar));
        }

        internal static bool? GetLayerConvention(AnimatorControllerLayer layer)
        {
            var values = OrdinaryValues(layer).Distinct().ToArray();
            return values.Length == 1 ? (bool?)values[0] : null;
        }

        internal static bool ResolveNew(string layerName, bool additive, IEnumerable<bool> layerValues,
            IEnumerable<bool> controllerValues, IEnumerable<bool> avatarValues = null)
        {
            if (additive) return true;

            var values = layerValues.Distinct().ToArray();
            if (values.Length > 1)
                throw new InvalidOperationException($"FX layer '{layerName}' mixes Write Defaults. Specify writeDefaults explicitly for the new state.");
            if (values.Length == 1) return values[0];

            values = controllerValues.Distinct().ToArray();
            if (values.Length > 1)
                throw new InvalidOperationException("The FX controller mixes Write Defaults and the target layer has no ordinary states. Specify writeDefaults explicitly for the new state.");
            if (values.Length == 1) return values[0];

            values = (avatarValues ?? Enumerable.Empty<bool>()).Distinct().ToArray();
            if (values.Length > 1)
                throw new InvalidOperationException("The avatar's other playable controllers mix Write Defaults. Specify writeDefaults explicitly for the new state.");
            return values.Length == 0 || values[0];
        }

        private static IEnumerable<bool> GetAvatarOrdinaryValues(Component avatar)
        {
            if (avatar == null) yield break;
            foreach (var controller in AvatarServices.OtherPlayableControllers(avatar))
                foreach (var value in controller.layers.SelectMany(OrdinaryValues)) yield return value;
        }

        internal static bool HasEmptyMotion(Motion motion) => motion == null
            || (motion is AnimationClip clip && clip.empty)
            || (motion is BlendTree tree && tree.children.Any(child => HasEmptyMotion(child.motion)));

        internal static void RequireUsableMotion(string stateName, bool writeDefaults, bool emptyMotion)
        {
            if (!writeDefaults && emptyMotion)
                throw new InvalidOperationException($"Write Defaults is Off on state '{stateName}'. Use a non-empty motion clip (motionClipPath) before writing this state.");
        }

        internal static bool IsDirectBlendTree(AnimatorState state) =>
            state.motion is BlendTree tree && tree.blendType == BlendTreeType.Direct;

        private static IEnumerable<bool> OrdinaryValues(AnimatorControllerLayer layer) =>
            layer == null || layer.blendingMode == AnimatorLayerBlendingMode.Additive
                ? Enumerable.Empty<bool>() : OrdinaryValues(layer.stateMachine);

        private static IEnumerable<bool> OrdinaryValues(AnimatorStateMachine machine)
        {
            if (machine == null) yield break;
            foreach (var child in machine.states)
                if (child.state != null && !IsDirectBlendTree(child.state))
                    yield return child.state.writeDefaultValues;
            foreach (var child in machine.stateMachines)
                foreach (var value in OrdinaryValues(child.stateMachine))
                    yield return value;
        }
    }
}
