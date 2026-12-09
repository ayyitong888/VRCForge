using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text;
using VRCForge.Core.MCP;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.Animations;
using UnityEngine;

namespace VRCForge.Editor
{
    [VRCForgeCommand(
        toolId: "vrc_scan_fx_animator",
        ReadMode = VRCForgeReadMode.ReportWithoutRefresh,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Scan a VRChat avatar FX AnimatorController into a read-only layer/state/transition inventory."
    )]
    public static class ComponentTools
    {
        public const string ScanFxAnimatorToolName = "vrc_scan_fx_animator";
        public const string DefaultOutputPath = "Assets/VRCForge/fx_animator_inventory.json";

        public class ScanFxAnimatorParameters
        {
            [VRCForgeInput("Optional avatar root hierarchy path. If empty, the first scene avatar descriptor is used.", IsRequired = false)]
            public string avatarPath { get; set; } = "";

            [VRCForgeInput("Optional AnimatorController asset path. If set, this overrides avatar FX lookup.", IsRequired = false)]
            public string controllerPath { get; set; } = "";

            [VRCForgeInput("Exact avatar renderer hierarchy path for optional source prefab blendshape weights.", IsRequired = false)]
            public string authorDefaultsRendererPath { get; set; } = "";

            [VRCForgeInput("Exact blendshape names to read on the selected renderer's source prefab.", IsRequired = false)]
            public List<string> authorDefaultsBlendshapeNames { get; set; }

            [VRCForgeInput("Identify chest size shapes from the selected renderer's source mesh geometry.", IsRequired = false)]
            public bool measureSourceChestSizeKeys { get; set; }

            [VRCForgeInput("Asset-relative or absolute output path. Leave empty to skip writing JSON.", IsRequired = false)]
            public string outputPath { get; set; } = DefaultOutputPath;

            [VRCForgeInput("Refresh the Unity AssetDatabase after writing JSON.", IsRequired = false)]
            public bool? refreshAssets { get; set; } = true;
        }

        [MenuItem("VRCForge/Scan FX Animator")]
        public static void ScanFxAnimatorFromMenu()
        {
            var payload = BuildFxAnimatorPayload("", "");
            var absolutePath = WriteJson(DefaultOutputPath, payload, true, out _, out _);
            Debug.Log($"[{ScanFxAnimatorToolName}] FX animator scan complete: {absolutePath}");
        }

        public static object HandleCommand(JObject @params)
        {
            var parameters = (@params ?? new JObject()).ToObject<ScanFxAnimatorParameters>()
                ?? new ScanFxAnimatorParameters();

            try
            {
                var payload = BuildFxAnimatorPayload(parameters.avatarPath ?? "", parameters.controllerPath ?? "",
                    parameters.authorDefaultsRendererPath, parameters.authorDefaultsBlendshapeNames,
                    parameters.measureSourceChestSizeKeys);
                var requestedPath = parameters.outputPath ?? "";
                if (!string.IsNullOrWhiteSpace(requestedPath))
                {
                    var absolutePath = WriteJson(requestedPath, payload, parameters.refreshAssets ?? true, out var beforeSnapshot, out var afterSnapshot);
                    payload.outputPath = ToAssetRelativePath(absolutePath);
                    payload.absoluteOutputPath = absolutePath.Replace("\\", "/");
                    payload.before = beforeSnapshot;
                    payload.after = afterSnapshot;
                    payload.affected = new { count = 1, items = new[] { payload.outputPath }, handle = payload.outputPath };
                }

                return VRCForgeToolResult.Completed(
                    $"Scanned FX animator with {payload.summary.layerCount} layer(s), {payload.summary.stateCount} state(s), and {payload.summary.transitionCount} transition(s).",
                    payload);
            }
            catch (Exception ex)
            {
                return VRCForgeToolResult.FailedWithException($"FX animator scan failed: {ex.Message}\n{ex.StackTrace}", ex);
            }
        }

        private static FxAnimatorPayload BuildFxAnimatorPayload(string avatarPath, string controllerPath,
            string authorDefaultsRendererPath = null, List<string> authorDefaultsBlendshapeNames = null,
            bool measureSourceChestSizeKeys = false)
        {
            var descriptor = string.IsNullOrWhiteSpace(controllerPath) ? ResolveAvatarDescriptor(avatarPath) : null;
            var authorDescriptor = authorDefaultsRendererPath != null && descriptor != null
                ? PrefabUtility.GetCorrespondingObjectFromSource(descriptor) : null;
            var sourceController = authorDescriptor is VRC.SDK3.Avatars.Components.VRCAvatarDescriptor authorAvatar
                ? AvatarAuthoringCrudCore.GetFxController(authorAvatar) : null;
            var controller = !string.IsNullOrWhiteSpace(controllerPath)
                ? LoadController(controllerPath)
                : sourceController ?? ResolveFxController(descriptor, required: !measureSourceChestSizeKeys);
            var controllerAssetPath = controller != null ? AssetDatabase.GetAssetPath(controller) : "";
            var layers = new List<LayerItem>();
            var allTransitions = new List<TransitionItem>();
            var clipMap = new Dictionary<string, ClipItem>(StringComparer.OrdinalIgnoreCase);
            var usedParameters = new HashSet<string>(StringComparer.OrdinalIgnoreCase);

            foreach (var layer in controller?.layers ?? Array.Empty<AnimatorControllerLayer>())
            {
                var layerStates = new List<StateItem>();
                var layerTransitions = new List<TransitionItem>();
                var layerStateMachines = new List<StateMachineItem>();
                var layerEntryTransitions = new List<TransitionItem>();
                var layerMachineTransitions = new List<TransitionItem>();
                var statePaths = new Dictionary<AnimatorState, string>();
                var machinePaths = new Dictionary<AnimatorStateMachine, string>();
                BuildStatePathIndex(layer.stateMachine, "", statePaths, machinePaths);
                ScanStateMachine(
                    layer.stateMachine,
                    layer.name,
                    "",
                    layerStates,
                    layerTransitions,
                    layerStateMachines,
                    layerEntryTransitions,
                    layerMachineTransitions,
                    statePaths,
                    machinePaths,
                    clipMap,
                    usedParameters);

                layers.Add(new LayerItem
                {
                    name = layer.name,
                    default_weight = layer.defaultWeight,
                    blending_mode = layer.blendingMode.ToString(),
                    synced_layer_index = layer.syncedLayerIndex,
                    state_count = layerStates.Count,
                    transition_count = layerTransitions.Count,
                    states = layerStates,
                    transitions = layerTransitions,
                    state_machines = layerStateMachines,
                    entry_transitions = layerEntryTransitions,
                    machine_transitions = layerMachineTransitions
                });

                allTransitions.AddRange(layerTransitions);
            }

            var controllerParameters = (controller?.parameters ?? Array.Empty<AnimatorControllerParameter>())
                .Select(parameter => new ControllerParameterItem
                {
                    name = parameter.name,
                    type = parameter.type.ToString(),
                    default_bool = parameter.defaultBool,
                    default_float = parameter.defaultFloat,
                    default_int = parameter.defaultInt,
                    used_by_condition = usedParameters.Contains(parameter.name)
                })
                .OrderBy(parameter => parameter.name, StringComparer.OrdinalIgnoreCase)
                .ToList();

            var toggleGroups = BuildToggleGroups(layers, allTransitions, controllerParameters, clipMap.Values.ToList());

            return new FxAnimatorPayload
            {
                type = "fx_animator_snapshot",
                version = "0.1",
                id = $"fx_{DateTime.UtcNow:yyyyMMdd_HHmmss}",
                created_at = DateTime.UtcNow.ToString("O"),
                unity_project = Directory.GetParent(Application.dataPath)?.Name ?? "UnknownProject",
                avatar_name = descriptor != null ? descriptor.name : "",
                avatar_path = descriptor != null ? GetTransformPath(descriptor.transform) : "",
                controller_name = controller != null ? controller.name : "",
                controller_path = controllerAssetPath,
                author_prefab_blendshape_defaults = ReadAuthorPrefabBlendshapeDefaults(
                    descriptor, authorDefaultsRendererPath, authorDefaultsBlendshapeNames, measureSourceChestSizeKeys),
                author_menu = sourceController != null
                    ? AvatarControlScanner.ReadAuthorMenu(authorDescriptor, GetTransformPath(descriptor.transform)) : null,
                layers = layers,
                parameters = controllerParameters,
                animation_clips = clipMap.Values.OrderBy(clip => clip.asset_path, StringComparer.OrdinalIgnoreCase).ToList(),
                likely_toggle_groups = toggleGroups,
                summary = new FxAnimatorSummary
                {
                    layerCount = layers.Count,
                    stateCount = layers.Sum(layer => layer.state_count),
                    transitionCount = layers.Sum(layer => layer.transition_count),
                    controllerParameterCount = controllerParameters.Count,
                    usedParameterCount = usedParameters.Count,
                    clipCount = clipMap.Count,
                    likelyToggleGroupCount = toggleGroups.Count
                }
            };
        }

        private static object ReadAuthorPrefabBlendshapeDefaults(
            Component descriptor, string rendererPath, List<string> names, bool measureSourceChestSizeKeys)
        {
            if (descriptor == null || string.IsNullOrEmpty(rendererPath) ||
                (!measureSourceChestSizeKeys && (names == null || names.Count == 0)))
                return null;

            var renderers = descriptor.GetComponentsInChildren<SkinnedMeshRenderer>(true)
                .Where(renderer => GetTransformPath(renderer.transform) == rendererPath)
                .Take(2).ToArray();
            if (renderers.Length != 1)
                return null;

            var source = PrefabUtility.GetCorrespondingObjectFromSource(renderers[0]);
            if (source == null || source.sharedMesh == null)
                return null;
            var assetPath = AssetDatabase.GetAssetPath(source);
            if (string.IsNullOrEmpty(assetPath))
                return null;

            var sourceSizing = measureSourceChestSizeKeys
                ? SkinnedMeshChestMeasurement.ClassifySourceSizeKeys(source, source.sharedMesh) : null;
            var selected = sourceSizing != null ? sourceSizing.keys.Select(key => key.name) : names;
            var weights = new List<object>();
            foreach (var name in selected.Distinct(StringComparer.Ordinal))
            {
                if (string.IsNullOrEmpty(name))
                    return null;
                var index = source.sharedMesh.GetBlendShapeIndex(name);
                if (index < 0)
                    return null;
                var weight = source.GetBlendShapeWeight(index);
                if (float.IsNaN(weight) || float.IsInfinity(weight))
                    return null;
                weights.Add(new { name, weight });
            }
            if (sourceSizing != null)
                return new { assetPath, rendererPath, weights, sourceSizing };
            return new { assetPath, rendererPath, weights };
        }

        private static void ScanStateMachine(
            AnimatorStateMachine stateMachine,
            string layerName,
            string pathPrefix,
            List<StateItem> states,
            List<TransitionItem> transitions,
            List<StateMachineItem> stateMachines,
            List<TransitionItem> entryTransitions,
            List<TransitionItem> machineTransitions,
            Dictionary<AnimatorState, string> statePaths,
            Dictionary<AnimatorStateMachine, string> machinePaths,
            Dictionary<string, ClipItem> clipMap,
            HashSet<string> usedParameters)
        {
            if (stateMachine == null)
            {
                return;
            }

            foreach (var childState in stateMachine.states)
            {
                var state = childState.state;
                if (state == null)
                {
                    continue;
                }

                var statePath = string.IsNullOrWhiteSpace(pathPrefix)
                    ? state.name
                    : $"{pathPrefix}/{state.name}";
                var clips = ReadMotionClips(state.motion);
                foreach (var clip in clips)
                {
                    var clipPath = AssetDatabase.GetAssetPath(clip);
                    if (string.IsNullOrWhiteSpace(clipPath))
                    {
                        clipPath = clip.name;
                    }

                    if (!clipMap.ContainsKey(clipPath))
                    {
                        clipMap.Add(clipPath, new ClipItem
                        {
                            name = clip.name,
                            asset_path = clipPath,
                            length = clip.length,
                            frame_rate = clip.frameRate,
                            used_by_states = new List<string>()
                        });
                    }

                    clipMap[clipPath].used_by_states.Add($"{layerName}/{statePath}");
                }

                states.Add(new StateItem
                {
                    name = state.name,
                    state_path = statePath,
                    motion_name = state.motion != null ? state.motion.name : "",
                    motion_type = state.motion != null ? state.motion.GetType().Name : "",
                    speed = state.speed,
                    write_default_values = state.writeDefaultValues,
                    clip_paths = clips
                        .Select(clip => AssetDatabase.GetAssetPath(clip))
                        .Where(value => !string.IsNullOrWhiteSpace(value))
                        .Distinct(StringComparer.OrdinalIgnoreCase)
                        .OrderBy(value => value)
                        .ToList()
                });

                foreach (var transition in state.transitions ?? Array.Empty<AnimatorStateTransition>())
                {
                    transitions.Add(BuildTransitionItem(
                        layerName, statePath, pathPrefix, transition, "state", statePaths, machinePaths, usedParameters));
                }
            }

            var defaultStatePath = stateMachine.defaultState != null && statePaths.ContainsKey(stateMachine.defaultState)
                ? statePaths[stateMachine.defaultState]
                : "";
            stateMachines.Add(new StateMachineItem
            {
                name = stateMachine.name,
                state_machine_path = pathPrefix,
                default_state = stateMachine.defaultState != null ? stateMachine.defaultState.name : "",
                default_state_path = defaultStatePath
            });

            foreach (var transition in stateMachine.entryTransitions ?? Array.Empty<AnimatorTransition>())
            {
                entryTransitions.Add(BuildTransitionItem(
                    layerName, "Entry", pathPrefix, transition, "entry", statePaths, machinePaths, usedParameters));
            }

            foreach (var transition in stateMachine.anyStateTransitions ?? Array.Empty<AnimatorStateTransition>())
            {
                transitions.Add(BuildTransitionItem(
                    layerName, "AnyState", pathPrefix, transition, "any_state", statePaths, machinePaths, usedParameters));
            }

            foreach (var childMachine in stateMachine.stateMachines)
            {
                var childPath = string.IsNullOrWhiteSpace(pathPrefix)
                    ? childMachine.stateMachine.name
                    : $"{pathPrefix}/{childMachine.stateMachine.name}";
                foreach (var transition in stateMachine.GetStateMachineTransitions(childMachine.stateMachine) ?? Array.Empty<AnimatorTransition>())
                {
                    machineTransitions.Add(BuildTransitionItem(
                        layerName,
                        childMachine.stateMachine.name,
                        childPath,
                        transition,
                        "state_machine",
                        statePaths,
                        machinePaths,
                        usedParameters));
                }
                ScanStateMachine(
                    childMachine.stateMachine,
                    layerName,
                    childPath,
                    states,
                    transitions,
                    stateMachines,
                    entryTransitions,
                    machineTransitions,
                    statePaths,
                    machinePaths,
                    clipMap,
                    usedParameters);
            }
        }

        private static void BuildStatePathIndex(
            AnimatorStateMachine stateMachine,
            string pathPrefix,
            Dictionary<AnimatorState, string> statePaths,
            Dictionary<AnimatorStateMachine, string> machinePaths)
        {
            if (stateMachine == null)
            {
                return;
            }

            machinePaths[stateMachine] = pathPrefix;
            foreach (var childState in stateMachine.states)
            {
                if (childState.state == null)
                {
                    continue;
                }
                statePaths[childState.state] = string.IsNullOrWhiteSpace(pathPrefix)
                    ? childState.state.name
                    : $"{pathPrefix}/{childState.state.name}";
            }
            foreach (var childMachine in stateMachine.stateMachines)
            {
                var childPath = string.IsNullOrWhiteSpace(pathPrefix)
                    ? childMachine.stateMachine.name
                    : $"{pathPrefix}/{childMachine.stateMachine.name}";
                BuildStatePathIndex(childMachine.stateMachine, childPath, statePaths, machinePaths);
            }
        }

        private static TransitionItem BuildTransitionItem(
            string layerName,
            string fromState,
            string fromMachinePath,
            AnimatorTransitionBase transition,
            string transitionKind,
            Dictionary<AnimatorState, string> statePaths,
            Dictionary<AnimatorStateMachine, string> machinePaths,
            HashSet<string> usedParameters)
        {
            var conditions = new List<ConditionItem>();
            var stateTransition = transition as AnimatorStateTransition;
            foreach (var condition in transition.conditions ?? Array.Empty<AnimatorCondition>())
            {
                if (!string.IsNullOrWhiteSpace(condition.parameter))
                {
                    usedParameters.Add(condition.parameter);
                }

                conditions.Add(new ConditionItem
                {
                    parameter = condition.parameter,
                    mode = condition.mode.ToString(),
                    threshold = condition.threshold
                });
            }

            return new TransitionItem
            {
                layer = layerName,
                from_state = fromState,
                to_state = transition.destinationState != null ? transition.destinationState.name : "",
                to_state_machine = transition.destinationStateMachine != null ? transition.destinationStateMachine.name : "",
                from_state_path = fromState,
                from_state_machine_path = fromMachinePath,
                to_state_path = transition.destinationState != null && statePaths.ContainsKey(transition.destinationState)
                    ? statePaths[transition.destinationState]
                    : "",
                to_state_machine_path = transition.destinationStateMachine != null && machinePaths.ContainsKey(transition.destinationStateMachine)
                    ? machinePaths[transition.destinationStateMachine]
                    : "",
                transition_kind = transitionKind,
                is_exit = transition.isExit,
                mute = transition.mute,
                solo = transition.solo,
                has_exit_time = stateTransition != null && stateTransition.hasExitTime,
                exit_time = stateTransition != null ? stateTransition.exitTime : 0f,
                duration = stateTransition != null ? stateTransition.duration : 0f,
                can_transition_to_self = stateTransition != null && stateTransition.canTransitionToSelf,
                interruption_source = stateTransition != null
                    ? FormatInterruptionSource(stateTransition.interruptionSource)
                    : "None",
                ordered_interruption = stateTransition != null && stateTransition.orderedInterruption,
                conditions = conditions
            };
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

        private static List<AnimationClip> ReadMotionClips(Motion motion)
        {
            var result = new List<AnimationClip>();
            if (motion == null)
            {
                return result;
            }

            if (motion is AnimationClip clip)
            {
                result.Add(clip);
                return result;
            }

            if (motion is BlendTree blendTree)
            {
                foreach (var child in blendTree.children)
                {
                    result.AddRange(ReadMotionClips(child.motion));
                }
            }

            return result
                .Where(item => item != null)
                .GroupBy(item => AssetDatabase.GetAssetPath(item))
                .Select(group => group.First())
                .ToList();
        }

        private static List<ToggleGroupItem> BuildToggleGroups(
            List<LayerItem> layers,
            List<TransitionItem> transitions,
            List<ControllerParameterItem> parameters,
            List<ClipItem> clips)
        {
            var boolParameters = new HashSet<string>(
                parameters
                    .Where(parameter => string.Equals(parameter.type, "Bool", StringComparison.OrdinalIgnoreCase))
                    .Select(parameter => parameter.name),
                StringComparer.OrdinalIgnoreCase);

            return transitions
                .SelectMany(transition => transition.conditions.Select(condition => new { transition, condition }))
                .Where(item => !string.IsNullOrWhiteSpace(item.condition.parameter))
                .GroupBy(item => item.condition.parameter, StringComparer.OrdinalIgnoreCase)
                .Where(group =>
                    boolParameters.Contains(group.Key)
                    || ContainsAny(group.Key, "toggle", "show", "hide", "enable", "cloth", "outfit", "wardrobe"))
                .Select(group =>
                {
                    var layerNames = group.Select(item => item.transition.layer)
                        .Distinct(StringComparer.OrdinalIgnoreCase)
                        .OrderBy(value => value)
                        .ToList();
                    var referencedStates = group
                        .Select(item => item.transition.to_state)
                        .Where(value => !string.IsNullOrWhiteSpace(value))
                        .Distinct(StringComparer.OrdinalIgnoreCase)
                        .OrderBy(value => value)
                        .ToList();
                    return new ToggleGroupItem
                    {
                        parameter = group.Key,
                        likely_reason = boolParameters.Contains(group.Key)
                            ? "Bool parameter used by FX transition conditions."
                            : "Parameter name and transition use look like a toggle.",
                        layers = layerNames,
                        referenced_states = referencedStates,
                        referenced_clip_paths = clips
                            .Where(clip => clip.used_by_states.Any(state => layerNames.Any(layer => state.StartsWith(layer + "/", StringComparison.OrdinalIgnoreCase))))
                            .Select(clip => clip.asset_path)
                            .Distinct(StringComparer.OrdinalIgnoreCase)
                            .OrderBy(value => value)
                            .Take(12)
                            .ToList()
                    };
                })
                .OrderBy(item => item.parameter, StringComparer.OrdinalIgnoreCase)
                .ToList();
        }

        private static AnimatorController LoadController(string controllerPath)
        {
            var controller = AssetDatabase.LoadAssetAtPath<AnimatorController>(NormalizeAssetPath(controllerPath));
            if (controller == null)
            {
                throw new InvalidOperationException($"AnimatorController not found: {controllerPath}");
            }

            return controller;
        }

        private static Component ResolveAvatarDescriptor(string avatarPath)
        {
            return AvatarAuthoringCrudCore.ResolveAvatarDescriptor(avatarPath);
        }

        private static AnimatorController ResolveFxController(Component descriptor, bool required)
        {
            var avatar = descriptor as VRC.SDK3.Avatars.Components.VRCAvatarDescriptor
                ?? throw new InvalidOperationException("The selected component is not a VRChat avatar descriptor.");
            var controller = AvatarAuthoringCrudCore.GetFxController(avatar);
            if (required && controller == null)
                throw new InvalidOperationException("No FX AnimatorController found on the avatar.");
            return controller;
        }

        private static bool ContainsAny(string value, params string[] keywords)
        {
            return keywords.Any(keyword => value.IndexOf(keyword, StringComparison.OrdinalIgnoreCase) >= 0);
        }

        private static object GetMemberValue(object source, string name)
        {
            if (source == null)
            {
                return null;
            }

            var flags = System.Reflection.BindingFlags.Instance
                | System.Reflection.BindingFlags.Public
                | System.Reflection.BindingFlags.NonPublic;
            var type = source.GetType();
            var field = type.GetField(name, flags);
            if (field != null)
            {
                return field.GetValue(source);
            }

            var property = type.GetProperty(name, flags);
            return property != null ? property.GetValue(source) : null;
        }

        private static bool IsSceneObject(Component component)
        {
            return component != null
                && component.gameObject.scene.IsValid()
                && component.gameObject.scene.isLoaded
                && !EditorUtility.IsPersistent(component);
        }

        private static Type FindType(string fullName)
        {
            foreach (var assembly in AppDomain.CurrentDomain.GetAssemblies())
            {
                try
                {
                    var type = assembly.GetType(fullName, false);
                    if (type != null)
                    {
                        return type;
                    }
                }
                catch
                {
                    // Ignore transient reflection failures from editor reloads.
                }
            }

            return null;
        }

        private static string GetTransformPath(Transform transform)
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

        private static string NormalizePath(string value)
        {
            return (value ?? string.Empty).Replace("\\", "/").Trim().Trim('/');
        }

        private static string NormalizeAssetPath(string value)
        {
            return (value ?? string.Empty).Replace("\\", "/").Trim();
        }

        private static string WriteJson(string requestedPath, object payload, bool refreshAssets, out JObject beforeSnapshot, out JObject afterSnapshot)
        {
            var absolutePath = ResolveToAbsolutePath(requestedPath);
            var directory = Path.GetDirectoryName(absolutePath);
            if (string.IsNullOrEmpty(directory))
            {
                throw new InvalidOperationException($"Cannot resolve parent folder for FX animator scan path: {requestedPath}");
            }

            Directory.CreateDirectory(directory);
            var before = ReadFileSnapshot(absolutePath);
            File.WriteAllText(absolutePath, JsonConvert.SerializeObject(payload, Formatting.Indented), Encoding.UTF8);
            AssetDatabase.SaveAssets();
            var after = ReadFileSnapshot(absolutePath);
            beforeSnapshot = before;
            afterSnapshot = after;

            if (refreshAssets)
            {
                AssetDatabase.Refresh();
            }

            return absolutePath;
        }

        private static JObject ReadFileSnapshot(string absolutePath)
        {
            if (!File.Exists(absolutePath))
            {
                return new JObject { ["exists"] = false, ["absolutePath"] = absolutePath.Replace("\\", "/") };
            }
            var text = File.ReadAllText(absolutePath, Encoding.UTF8);
            JToken content;
            try { content = JToken.Parse(text); }
            catch (JsonReaderException) { content = new JValue(text); }
            return new JObject
            {
                ["exists"] = true,
                ["absolutePath"] = absolutePath.Replace("\\", "/"),
                ["length"] = new FileInfo(absolutePath).Length,
                ["content"] = content
            };
        }

        private static string ResolveToAbsolutePath(string requestedPath)
        {
            return VRCForgeOutputPathGuard.ResolveManagedProjectOutputPath(requestedPath, "FX animator scan");
        }

        private static string ToAssetRelativePath(string absolutePath)
        {
            return VRCForgeOutputPathGuard.ToAssetRelativePath(absolutePath);
        }

        [Serializable]
        private class FxAnimatorPayload
        {
            public string type;
            public string version;
            public string id;
            public string created_at;
            public string unity_project;
            public string avatar_name;
            public string avatar_path;
            public string controller_name;
            public string controller_path;
            [JsonProperty(NullValueHandling = NullValueHandling.Ignore)]
            public object author_prefab_blendshape_defaults;
            [JsonProperty(NullValueHandling = NullValueHandling.Ignore)]
            public object author_menu;
            public List<LayerItem> layers;
            public List<ControllerParameterItem> parameters;
            public List<ClipItem> animation_clips;
            public List<ToggleGroupItem> likely_toggle_groups;
            public FxAnimatorSummary summary;
            public string outputPath;
            public string absoluteOutputPath;
            public object before;
            public object after;
            public object affected;
        }

        [Serializable]
        private class FxAnimatorSummary
        {
            public int layerCount;
            public int stateCount;
            public int transitionCount;
            public int controllerParameterCount;
            public int usedParameterCount;
            public int clipCount;
            public int likelyToggleGroupCount;
        }

        [Serializable]
        private class LayerItem
        {
            public string name;
            public float default_weight;
            public string blending_mode;
            public int synced_layer_index;
            public int state_count;
            public int transition_count;
            public List<StateItem> states;
            public List<TransitionItem> transitions;
            public List<StateMachineItem> state_machines;
            public List<TransitionItem> entry_transitions;
            public List<TransitionItem> machine_transitions;
        }

        [Serializable]
        private class StateMachineItem
        {
            public string name;
            public string state_machine_path;
            public string default_state;
            public string default_state_path;
        }

        [Serializable]
        private class StateItem
        {
            public string name;
            public string state_path;
            public string motion_name;
            public string motion_type;
            public float speed;
            public bool write_default_values;
            public List<string> clip_paths;
        }

        [Serializable]
        private class TransitionItem
        {
            public string layer;
            public string from_state;
            public string to_state;
            public string to_state_machine;
            public string from_state_path;
            public string from_state_machine_path;
            public string to_state_path;
            public string to_state_machine_path;
            public string transition_kind;
            public bool is_exit;
            public bool mute;
            public bool solo;
            public bool has_exit_time;
            public float exit_time;
            public float duration;
            public bool can_transition_to_self;
            public string interruption_source;
            public bool ordered_interruption;
            public List<ConditionItem> conditions;
        }

        [Serializable]
        private class ConditionItem
        {
            public string parameter;
            public string mode;
            public float threshold;
        }

        [Serializable]
        private class ControllerParameterItem
        {
            public string name;
            public string type;
            public bool default_bool;
            public float default_float;
            public int default_int;
            public bool used_by_condition;
        }

        [Serializable]
        private class ClipItem
        {
            public string name;
            public string asset_path;
            public float length;
            public float frame_rate;
            public List<string> used_by_states;
        }

        [Serializable]
        private class ToggleGroupItem
        {
            public string parameter;
            public string likely_reason;
            public List<string> layers;
            public List<string> referenced_states;
            public List<string> referenced_clip_paths;
        }
    }
}
