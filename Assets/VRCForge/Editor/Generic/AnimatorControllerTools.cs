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
    [VRCForgeCommand(toolId: "vrc_create_animator_controller", PreviewMode = VRCForgePreviewMode.Explicit,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Create an empty AnimatorController asset. When to use: create a reusable AnimatorController at one exact Assets path. When NOT to use: modify or replace an existing controller. Supports preview.")]
    public static class CreateAnimatorControllerTool
    {
        public class Parameters
        {
            [VRCForgeInput("Exact new AnimatorController asset path under Assets, ending in .controller.", IsRequired = true)] public string controllerPath { get; set; } = "";
            [VRCForgeInput("Return a non-mutating path preview.", IsRequired = false)] public bool? preview { get; set; } = false;
        }

        public static object HandleCommand(JObject args)
        {
            var recovery = new WriteAnimationCurveTool.AssetEditRecovery();
            var started = false;
            try
            {
                args ??= new JObject();
                var path = AvatarPrimitiveCrudCore.NormalizeAssetPath((string)args["controllerPath"]);
                if (!path.StartsWith("Assets/", StringComparison.Ordinal) || !path.EndsWith(".controller", StringComparison.OrdinalIgnoreCase))
                    throw new InvalidOperationException("controllerPath must be an Assets/*.controller path.");
                if (AssetDatabase.LoadMainAssetAtPath(path) != null || SceneObjectCopyCore.AssetOrMetaExists(path)) throw new InvalidOperationException("AnimatorController destination is occupied: " + path);
                GeneratedAssetPaths.ValidateNewAssetPath(path);
                if (args.Value<bool?>("preview") == true)
                    return VRCForgeToolResult.Completed("Preview: would create an empty AnimatorController.", new { ok = true, preview = true, controllerPath = path, checkpointAssetPaths = new[] { path } });
                recovery.Capture(path); recovery.Begin(); started = true;
                AvatarPrimitiveCrudCore.EnsureAssetFolder(Path.GetDirectoryName(path).Replace("\\", "/"));
                var controller = AnimatorController.CreateAnimatorControllerAtPath(path);
                Undo.RegisterCreatedObjectUndo(controller, "VRCForge: Create AnimatorController");
                AssetDatabase.SaveAssetIfDirty(controller);
                AssetDatabase.ImportAsset(path, ImportAssetOptions.ForceSynchronousImport | ImportAssetOptions.ForceUpdate);
                var readback = AssetDatabase.LoadAssetAtPath<AnimatorController>(path) ?? throw new InvalidOperationException("Created AnimatorController could not be read back.");
                if (readback.layers.Length != 1 || readback.parameters.Length != 0) throw new InvalidOperationException("Created AnimatorController was not empty.");
                var evidence = SceneObjectCopyCore.ReadStableAssetEvidence(path, "AnimatorController creation readback");
                recovery.Complete();
                return VRCForgeToolResult.Completed("Empty AnimatorController created.", new { ok = true, executed = true, changed = true, verified = true, controllerPath = path, assetGuid = evidence.Guid, readback = new { layerCount = readback.layers.Length, parameterCount = readback.parameters.Length } });
            }
            catch (Exception ex) { return WriteAnimationCurveTool.EditFailure("create_animator_controller_rejected", ex, started, started ? "unity_mutation" : "pre_mutation_validation", recovery); }
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_manage_fx_animator",
        PreviewMode = VRCForgePreviewMode.Explicit,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "When to use: through approval edit states, layers and transitions of one controllerPath or the Avatar FX controller. When NOT to use: multiple controllers, deleting referenced parameters, or silently creating batch motion assets. Negative example: use scan_fx_animator for inspection."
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
            [VRCForgeInput("Optional Avatar path used only if no explicit controller is provided.", IsRequired = false)] public string avatarPath { get; set; } = "";
            [VRCForgeInput("Asset directory for a newly created FX controller or motion clip.", IsRequired = false)] public string assetDir { get; set; } = "";
            [VRCForgeInput("FX layer name.", IsRequired = false)] public string layerName { get; set; } = "";
            [VRCForgeInput("State name.", IsRequired = false)] public string stateName { get; set; } = "";
            [VRCForgeInput("Destination state name for a transition.", IsRequired = false)] public string destinationStateName { get; set; } = "";
            [VRCForgeInput("Optional exact source state name for a state-to-state transition. Omit to use Any State.", IsRequired = false)] public string sourceStateName { get; set; } = "";
            [VRCForgeInput("Exact AnimatorController asset path. If present, edit this controller without resolving an Avatar.", IsRequired = false)] public string controllerPath { get; set; } = "";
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
                var explicitPath = AvatarPrimitiveCrudCore.NormalizeAssetPath((string)@params["controllerPath"] ?? (string)@params["fxControllerPath"]);
                var descriptor = explicitPath.Length == 0 ? AvatarServices.ResolveDescriptor((string)@params["avatarPath"] ?? "") : null;
                var controller = AnimatorControllerAssets.Resolve(descriptor, explicitPath);
                var owner = descriptor != null ? descriptor.name : controller.name;
                var assetDir = AvatarPrimitiveCrudCore.NormalizeAssetDir((string)@params["assetDir"], owner, GeneratedAssetPaths.Controllers);
                var animationAssetDir = AvatarPrimitiveCrudCore.NormalizeAssetDir((string)@params["assetDir"], owner, GeneratedAssetPaths.Animations);
                if (@params["expectedSpeed"] != null
                    && action != "ensure_state" && action != "update_state")
                    throw new InvalidOperationException("State preconditions require ensure_state or update_state.");
                var controllerPath = controller != null ? AssetDatabase.GetAssetPath(controller)
                    : action == "delete_parameter" ? ""
                    : GeneratedAssetPaths.UniqueAssetPath($"{assetDir}/{AvatarPrimitiveCrudCore.Sanitize(owner, "Avatar")}_FX.controller");
                var motionClipPath = AvatarPrimitiveCrudCore.NormalizeAssetPath(@params["motionClipPath"]?.ToString() ?? "");
                var editsState = action == "ensure_state" || action == "update_state";
                var assignedClip = editsState && !string.IsNullOrEmpty(motionClipPath)
                    ? AssetDatabase.LoadAssetAtPath<AnimationClip>(motionClipPath) : null;
                if (editsState && !string.IsNullOrEmpty(motionClipPath))
                {
                    if (descriptor != null)
                        WriteAnimationCurveTool.ValidateClipBindings(descriptor.gameObject, assignedClip);
                    else if (!string.IsNullOrWhiteSpace((string)@params["animatorRootPath"]))
                        WriteAnimationCurveTool.ValidateClipBindings(WriteAnimationCurveTool.ResolveBindingRoot(@params), assignedClip);
                }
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
                    avatarPath = descriptor != null ? AvatarPrimitiveCrudCore.GetTransformPath(descriptor.transform) : "",
                    avatarName = descriptor != null ? descriptor.name : "",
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
                    var writeDefaults = AnimatorWriteDefaults.Resolve(controller, layer, @params["writeDefaults"]?.Value<bool?>(), existing, descriptor);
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
                if (createdController) controller = AvatarServices.EnsureFxController(descriptor, assetDir, controllerPath);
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
                if (createdController && AvatarServices.FxController(descriptor) != readbackController)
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
                WriteAnimationCurveTool.AddTimingCurve(clip);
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
                        mode = AnimatorControllerAssets.ParseConditionMode(item["mode"]?.ToString() ?? "Equals"),
                        threshold = item["threshold"]?.Value<float?>() ?? 0f
                    });
                }
            }
            else if (@params["parameterName"] != null)
            {
                result.Add(new ConditionSpec
                {
                    parameter = @params["parameterName"].ToString(),
                    mode = AnimatorControllerAssets.ParseConditionMode(@params["conditionMode"]?.ToString() ?? "Equals"),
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
