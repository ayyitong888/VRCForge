using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text;
using System.Security.Cryptography;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.Animations;
using UnityEngine;
using VRC.SDK3.Avatars.Components;
using VRC.SDK3.Avatars.ScriptableObjects;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    // Detects VRChat "int-exclusive wardrobe(s)" by reconciling the native triangle:
    //   1) an Int parameter in VRCExpressionParameters (the source of truth),
    //   2) menu Toggle controls bound to that Int with distinct values (recurses SubMenus),
    //   3) an FX AnimatorController layer whose Any State -> state transitions are gated on
    //      "<intParam> Equals N", each state pointing at one clip.
    // For every outfit it also reads the clip's m_IsActive curves (which objects it turns
    // on vs off) and the state's Write Defaults flag, because exclusivity in this style
    // relies on WD + scene-default-off alternates. This is read-only.
    [VRCForgeCommand(
        toolId: "vrc_scan_wardrobe",
        ReadMode = VRCForgeReadMode.ReportOnly,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = AvatarCommandDescriptions.ScanWardrobe
    )]
    public static class WardrobeScanner
    {
        public class Parameters
        {
            [VRCForgeInput("Avatar root path; empty is allowed only when the descriptor selection is unambiguous.", IsRequired = false)]
            public string avatarPath { get; set; } = "";
            [VRCForgeInput("Optional output JSON path. Omit to return the scan only.", IsRequired = false)]
            public string outputPath { get; set; } = "";
        }

        public static object HandleCommand(JObject @params)
        {
            try
            {
                var avatarPath = (@params?["avatarPath"]?.ToString() ?? string.Empty).Trim();
                var outputPath = (@params?["outputPath"]?.ToString() ?? string.Empty).Trim();

                var descriptor = ResolveAvatarDescriptor(avatarPath);
                var avatarRootPath = GetTransformPath(descriptor.transform);

                var intParameters = ReadIntParameters(descriptor);

                var menuToggles = new List<MenuToggle>();
                ReadMenuToggles(descriptor.expressionsMenu, "", menuToggles, new HashSet<int>(), 0);

                var fxController = GetFxController(descriptor);
                var fxControllerPath = fxController != null ? AssetDatabase.GetAssetPath(fxController) : "";
                var fxLayers = fxController != null ? ReadFxLayers(fxController) : new List<FxLayerInfo>();

                var wardrobeCandidates = new List<object>();
                var looseControls = new List<object>();
                var wardrobes = BuildWardrobes(intParameters, menuToggles, fxLayers, wardrobeCandidates, looseControls);
                var fingerprint = ComputeStableFingerprint(new
                {
                    schema = "vrcforge.wardrobe-fingerprint.v1",
                    avatarPath = avatarRootPath,
                    fxControllerPath,
                    wardrobes,
                    wardrobeCandidates,
                    looseControls
                });

                var payload = new
                {
                    ok = true,
                    avatarPath = avatarRootPath,
                    avatarName = descriptor.name,
                    fxControllerPath,
                    intParameterCount = intParameters.Count,
                    menuToggleCount = menuToggles.Count,
                    fxLayerCount = fxLayers.Count,
                    wardrobeCount = wardrobes.Count,
                    wardrobeCandidateCount = wardrobeCandidates.Count,
                    wardrobeCandidates,
                    looseControlCount = looseControls.Count,
                    looseControls,
                    wardrobes,
                    fingerprint
                };

                var jsonPath = WriteJsonIfRequested(outputPath, payload);

                return VRCForgeToolResult.Completed(
                    $"Detected {wardrobes.Count} wardrobe(s), {wardrobeCandidates.Count} candidate wardrobe(s), and {looseControls.Count} loose control group(s) on '{descriptor.name}'.",
                    new
                    {
                        ok = true,
                        jsonPath,
                        avatarPath = avatarRootPath,
                        avatarName = descriptor.name,
                        fxControllerPath,
                        wardrobeCount = wardrobes.Count,
                        wardrobeCandidateCount = wardrobeCandidates.Count,
                        wardrobeCandidates,
                        looseControlCount = looseControls.Count,
                        looseControls,
                        wardrobes,
                        fingerprint
                    });
            }
            catch (Exception ex)
            {
                return VRCForgeToolResult.FailedWithException($"Wardrobe scan failed: {ex.Message}\n{ex.StackTrace}", ex);
            }
        }

        internal static string ComputeStableFingerprintForAvatar(string avatarPath)
        {
            var descriptor = ResolveAvatarDescriptor(avatarPath);
            var avatarRootPath = GetTransformPath(descriptor.transform);
            var intParameters = ReadIntParameters(descriptor);
            var menuToggles = new List<MenuToggle>();
            ReadMenuToggles(descriptor.expressionsMenu, "", menuToggles, new HashSet<int>(), 0);
            var fxController = GetFxController(descriptor);
            var fxControllerPath = fxController != null ? AssetDatabase.GetAssetPath(fxController) : "";
            var fxLayers = fxController != null ? ReadFxLayers(fxController) : new List<FxLayerInfo>();
            var wardrobeCandidates = new List<object>();
            var looseControls = new List<object>();
            var wardrobes = BuildWardrobes(intParameters, menuToggles, fxLayers, wardrobeCandidates, looseControls);
            return ComputeStableFingerprint(new
            {
                schema = "vrcforge.wardrobe-fingerprint.v1",
                avatarPath = avatarRootPath,
                fxControllerPath,
                wardrobes,
                wardrobeCandidates,
                looseControls
            });
        }

        private static JToken CanonicalizeToken(JToken token)
        {
            if (token is JObject valueObject)
            {
                var result = new JObject();
                foreach (var property in valueObject.Properties().OrderBy(item => item.Name, StringComparer.Ordinal))
                {
                    result.Add(property.Name, CanonicalizeToken(property.Value));
                }
                return result;
            }
            if (token is JArray valueArray)
            {
                return new JArray(valueArray.Select(CanonicalizeToken));
            }
            return token.DeepClone();
        }

        private static string ComputeStableFingerprint(object value)
        {
            var json = CanonicalizeToken(JToken.FromObject(value)).ToString(Formatting.None);
            using (var sha = SHA256.Create())
            {
                return BitConverter.ToString(sha.ComputeHash(Encoding.UTF8.GetBytes(json))).Replace("-", "").ToLowerInvariant();
            }
        }

        // --- 1. Expression parameters (Int only) -------------------------------------

        private static List<ParamInfo> ReadIntParameters(VRCAvatarDescriptor descriptor)
        {
            var result = new List<ParamInfo>();
            var asset = descriptor.expressionParameters;
            if (asset == null || asset.parameters == null)
            {
                return result;
            }

            foreach (var parameter in asset.parameters)
            {
                if (parameter == null)
                {
                    continue;
                }
                if (parameter.valueType != VRCExpressionParameters.ValueType.Int)
                {
                    continue;
                }
                result.Add(new ParamInfo
                {
                    name = parameter.name ?? "",
                    defaultValue = Mathf.RoundToInt(parameter.defaultValue),
                    saved = parameter.saved,
                    networkSynced = parameter.networkSynced
                });
            }

            return result;
        }

        // --- 2. Menu toggles (recursive, capture value) ------------------------------

        private static void ReadMenuToggles(
            VRCExpressionsMenu menu,
            string parentPath,
            List<MenuToggle> sink,
            HashSet<int> visited,
            int depth)
        {
            if (menu == null || depth > 8)
            {
                return;
            }
            if (!visited.Add(menu.GetInstanceID()))
            {
                return;
            }
            if (menu.controls == null)
            {
                return;
            }

            foreach (var control in menu.controls)
            {
                if (control == null)
                {
                    continue;
                }

                var name = control.name ?? "";
                var menuPath = string.IsNullOrWhiteSpace(parentPath) ? name : $"{parentPath}/{name}";
                var parameterName = control.parameter != null ? (control.parameter.name ?? "") : "";

                if (!string.IsNullOrWhiteSpace(parameterName))
                {
                    sink.Add(new MenuToggle
                    {
                        menuName = name,
                        menuPath = menuPath,
                        parameterName = parameterName,
                        value = Mathf.RoundToInt(control.value),
                        controlType = control.type.ToString()
                    });
                }

                if (control.type == VRCExpressionsMenu.Control.ControlType.SubMenu && control.subMenu != null)
                {
                    ReadMenuToggles(control.subMenu, menuPath, sink, visited, depth + 1);
                }
            }
        }

        // --- 3. FX layers / states / Any-State transitions ---------------------------

        private static AnimatorController GetFxController(VRCAvatarDescriptor descriptor)
        {
            if (descriptor.baseAnimationLayers == null)
            {
                return null;
            }

            foreach (var layer in descriptor.baseAnimationLayers)
            {
                if (layer.type == VRCAvatarDescriptor.AnimLayerType.FX && !layer.isDefault)
                {
                    if (layer.animatorController is AnimatorController controller)
                    {
                        return controller;
                    }
                }
            }

            // Fallback: any FX layer with a controller.
            foreach (var layer in descriptor.baseAnimationLayers)
            {
                if (layer.type == VRCAvatarDescriptor.AnimLayerType.FX
                    && layer.animatorController is AnimatorController controller)
                {
                    return controller;
                }
            }

            return null;
        }

        private static List<FxLayerInfo> ReadFxLayers(AnimatorController controller)
        {
            var layers = new List<FxLayerInfo>();
            foreach (var layer in controller.layers)
            {
                if (layer == null || layer.stateMachine == null)
                {
                    continue;
                }

                var info = new FxLayerInfo
                {
                    name = layer.name ?? "",
                    defaultStateName = layer.stateMachine.defaultState != null ? layer.stateMachine.defaultState.name : "",
                    states = new List<FxState>(),
                    anyStateEquals = new List<AnyStateEquals>(),
                    stateEquals = new List<AnyStateEquals>()
                };

                CollectStates(layer.stateMachine, info.states, "root");
                CollectAnyStateEquals(layer.stateMachine, info.anyStateEquals, "root");
                CollectStateEquals(layer.stateMachine, info.stateEquals, "root");
                layers.Add(info);
            }

            return layers;
        }

        private static string BuildStatePath(string machinePath, int index, string stateName)
        {
            return machinePath + "/state[" + index + "]/" + (stateName ?? "");
        }

        private static string BuildMachinePath(string parentPath, int index, string machineName)
        {
            return parentPath + "/machine[" + index + "]/" + (machineName ?? "");
        }

        private static string FindStatePath(AnimatorStateMachine machine, string machinePath, AnimatorState target)
        {
            if (machine == null || target == null)
            {
                return "";
            }
            var states = machine.states ?? Array.Empty<ChildAnimatorState>();
            for (var index = 0; index < states.Length; index++)
            {
                if (states[index].state == target)
                {
                    return BuildStatePath(machinePath, index, target.name);
                }
            }
            return "";
        }

        private static void CollectStates(AnimatorStateMachine machine, List<FxState> sink, string machinePath)
        {
            if (machine == null)
            {
                return;
            }

            var states = machine.states ?? Array.Empty<ChildAnimatorState>();
            for (var index = 0; index < states.Length; index++)
            {
                var state = states[index].state;
                if (state == null)
                {
                    continue;
                }

                var clip = state.motion as AnimationClip;
                var clipPath = clip != null ? AssetDatabase.GetAssetPath(clip) : "";
                var on = new List<string>();
                var off = new List<string>();
                ReadClipToggles(clip, on, off);

                sink.Add(new FxState
                {
                    name = state.name ?? "",
                    statePath = BuildStatePath(machinePath, index, state.name),
                    motionName = state.motion != null ? state.motion.name : "",
                    clipPath = clipPath,
                    writeDefaults = state.writeDefaultValues,
                    onObjects = on,
                    offObjects = off
                });
            }

            var subMachines = machine.stateMachines ?? Array.Empty<ChildAnimatorStateMachine>();
            for (var index = 0; index < subMachines.Length; index++)
            {
                var sub = subMachines[index];
                CollectStates(sub.stateMachine, sink, BuildMachinePath(machinePath, index, sub.stateMachine != null ? sub.stateMachine.name : ""));
            }
        }

        private static List<string> ConditionParameters(AnimatorCondition[] conditions)
        {
            return (conditions ?? Array.Empty<AnimatorCondition>())
                .Select(condition => condition.parameter ?? "")
                .Distinct(StringComparer.Ordinal)
                .ToList();
        }

        private static void CollectAnyStateEquals(AnimatorStateMachine machine, List<AnyStateEquals> sink, string machinePath)
        {
            if (machine == null)
            {
                return;
            }

            foreach (var transition in machine.anyStateTransitions ?? Array.Empty<AnimatorStateTransition>())
            {
                if (transition == null || transition.destinationState == null || transition.conditions == null)
                {
                    continue;
                }

                var conditions = transition.conditions;
                var conditionParameters = ConditionParameters(conditions);
                foreach (var condition in conditions)
                {
                    if (condition.mode != AnimatorConditionMode.Equals)
                    {
                        continue;
                    }
                    sink.Add(new AnyStateEquals
                    {
                        stateName = transition.destinationState.name ?? "",
                        destinationStatePath = FindStatePath(machine, machinePath, transition.destinationState),
                        parameter = condition.parameter ?? "",
                        value = Mathf.RoundToInt(condition.threshold),
                        sourceStateName = "AnyState",
                        transitionType = "any_state",
                        conditionCount = conditions.Length,
                        conditionParameters = conditionParameters
                    });
                }
            }

            var subMachines = machine.stateMachines ?? Array.Empty<ChildAnimatorStateMachine>();
            for (var index = 0; index < subMachines.Length; index++)
            {
                var sub = subMachines[index];
                CollectAnyStateEquals(sub.stateMachine, sink, BuildMachinePath(machinePath, index, sub.stateMachine != null ? sub.stateMachine.name : ""));
            }
        }

        private static void CollectStateEquals(AnimatorStateMachine machine, List<AnyStateEquals> sink, string machinePath)
        {
            if (machine == null)
            {
                return;
            }

            var states = machine.states ?? Array.Empty<ChildAnimatorState>();
            for (var index = 0; index < states.Length; index++)
            {
                var source = states[index].state;
                if (source == null)
                {
                    continue;
                }

                foreach (var transition in source.transitions ?? Array.Empty<AnimatorStateTransition>())
                {
                    if (transition == null || transition.destinationState == null || transition.conditions == null)
                    {
                        continue;
                    }

                    var conditions = transition.conditions;
                    var conditionParameters = ConditionParameters(conditions);
                    foreach (var condition in conditions)
                    {
                        if (condition.mode != AnimatorConditionMode.Equals)
                        {
                            continue;
                        }
                        sink.Add(new AnyStateEquals
                        {
                            stateName = transition.destinationState.name ?? "",
                            destinationStatePath = FindStatePath(machine, machinePath, transition.destinationState),
                            sourceStatePath = BuildStatePath(machinePath, index, source.name),
                            parameter = condition.parameter ?? "",
                            value = Mathf.RoundToInt(condition.threshold),
                            sourceStateName = source.name ?? "",
                            transitionType = "state",
                            conditionCount = conditions.Length,
                            conditionParameters = conditionParameters
                        });
                    }
                }
            }

            var subMachines = machine.stateMachines ?? Array.Empty<ChildAnimatorStateMachine>();
            for (var index = 0; index < subMachines.Length; index++)
            {
                var sub = subMachines[index];
                CollectStateEquals(sub.stateMachine, sink, BuildMachinePath(machinePath, index, sub.stateMachine != null ? sub.stateMachine.name : ""));
            }
        }

        private static void ReadClipToggles(AnimationClip clip, List<string> onObjects, List<string> offObjects)
        {
            if (clip == null)
            {
                return;
            }

            foreach (var binding in AnimationUtility.GetCurveBindings(clip))
            {
                if (binding.type != typeof(GameObject) || binding.propertyName != "m_IsActive")
                {
                    continue;
                }

                var curve = AnimationUtility.GetEditorCurve(clip, binding);
                if (curve == null || curve.length == 0)
                {
                    continue;
                }

                var lastValue = curve.keys[curve.length - 1].value;
                if (lastValue >= 0.5f)
                {
                    onObjects.Add(binding.path);
                }
                else
                {
                    offObjects.Add(binding.path);
                }
            }
        }

        // --- 4. Reconcile the triangle -----------------------------------------------

        private static List<object> BuildWardrobes(
            List<ParamInfo> intParameters,
            List<MenuToggle> menuToggles,
            List<FxLayerInfo> fxLayers,
            List<object> wardrobeCandidates,
            List<object> looseControls)
        {
            var ranked = new List<KeyValuePair<float, object>>();

            foreach (var param in intParameters)
            {
                var togglesForParam = menuToggles
                    .Where(toggle => string.Equals(toggle.parameterName, param.name, StringComparison.Ordinal))
                    .ToList();

                var layer = fxLayers.FirstOrDefault(item =>
                    item.anyStateEquals.Concat(item.stateEquals)
                        .Any(equals => string.Equals(equals.parameter, param.name, StringComparison.Ordinal)));

                var hasToggles = togglesForParam.Count > 0;
                var hasFxLayer = layer != null;
                if (!hasToggles && !hasFxLayer)
                {
                    continue; // this int param is not a wardrobe.
                }

                var equalsForParam = layer != null
                    ? layer.anyStateEquals.Concat(layer.stateEquals)
                        .Where(equals => string.Equals(equals.parameter, param.name, StringComparison.Ordinal)).ToList()
                    : new List<AnyStateEquals>();

                var stateByPath = layer != null
                    ? layer.states
                        .Where(state => state != null && !string.IsNullOrWhiteSpace(state.statePath))
                        .ToDictionary(state => state.statePath, state => state)
                    : new Dictionary<string, FxState>();

                var values = new SortedSet<int>();
                foreach (var toggle in togglesForParam)
                {
                    values.Add(toggle.value);
                }
                foreach (var equals in equalsForParam)
                {
                    values.Add(equals.value);
                }

                var outfits = new List<object>();
                var missingDestinations = new List<int>();
                foreach (var value in values)
                {
                    var toggle = togglesForParam.FirstOrDefault(item => item.value == value);
                    var menuEntries = togglesForParam
                        .Where(item => item.value == value)
                        .Select(item => new
                        {
                            menuName = item.menuName ?? "",
                            menuPath = item.menuPath ?? "",
                            parameterName = item.parameterName ?? "",
                            value = item.value,
                            controlType = item.controlType ?? ""
                        })
                        .ToList();
                    var equalsForValue = equalsForParam.Where(item => item.value == value).ToList();
                    var destinationPaths = equalsForValue
                        .Select(item => item.destinationStatePath ?? "")
                        .Distinct(StringComparer.Ordinal)
                        .ToList();
                    var resolvedDestinationPaths = destinationPaths
                        .Where(path => !string.IsNullOrWhiteSpace(path) && stateByPath.ContainsKey(path))
                        .ToList();
                    var hasUnresolvedDestination = equalsForValue.Any(item =>
                        string.IsNullOrWhiteSpace(item.destinationStatePath)
                        || !stateByPath.ContainsKey(item.destinationStatePath));
                    if (hasUnresolvedDestination || equalsForValue.Count == 0) missingDestinations.Add(value);
                    var hasAmbiguousDestination = resolvedDestinationPaths.Count > 1 || hasUnresolvedDestination;
                    var equals = resolvedDestinationPaths.Count == 1 && !hasUnresolvedDestination
                        ? equalsForValue.FirstOrDefault(item => item.destinationStatePath == resolvedDestinationPaths[0])
                        : null;
                    FxState state = equals != null ? stateByPath[equals.destinationStatePath] : null;
                    var fxCandidates = equalsForValue.Select(item =>
                    {
                        FxState candidateState = null;
                        if (!string.IsNullOrWhiteSpace(item.destinationStatePath)
                            && stateByPath.ContainsKey(item.destinationStatePath))
                        {
                            candidateState = stateByPath[item.destinationStatePath];
                        }
                        return new
                        {
                            fxStateName = candidateState?.name ?? item.stateName,
                            fxStatePath = item.destinationStatePath ?? "",
                            fxTransitionType = item.transitionType ?? "",
                            fxSourceStateName = item.sourceStateName ?? "",
                            clipPath = candidateState?.clipPath ?? "",
                            inFx = true,
                            destinationResolved = candidateState != null,
                            writeDefaults = candidateState?.writeDefaults,
                            conditionCount = item.conditionCount,
                            conditionParameters = item.conditionParameters ?? new List<string>()
                        };
                    }).ToList();

                    var onObjects = state != null ? state.onObjects : new List<string>();
                    var offObjects = state != null ? state.offObjects : new List<string>();

                    outfits.Add(new
                    {
                        value,
                        menuName = toggle?.menuName ?? "",
                        menuPath = toggle?.menuPath ?? "",
                        menuEntries,
                        inMenu = toggle != null,
                        fxStateName = state?.name ?? (equals?.stateName ?? ""),
                        fxStatePath = state?.statePath ?? (equals?.destinationStatePath ?? ""),
                        fxTransitionType = equals?.transitionType ?? "",
                        fxSourceStateName = equals?.sourceStateName ?? "",
                        inFx = equalsForValue.Count > 0,
                        fxCandidates,
                        clipPath = state?.clipPath ?? "",
                        writeDefaults = state?.writeDefaults,
                        onObjects,
                        offObjects,
                        isStripOrDefaultCandidate = state != null && onObjects.Count == 0
                    });
                }

                var wdStates = (layer?.states ?? new List<FxState>())
                    .Where(state => equalsForParam.Any(equals => equals.destinationStatePath == state.statePath))
                    .ToList();
                var onCount = wdStates.Count(state => state.writeDefaults);
                var complete = wdStates.Count > 0 && missingDestinations.Count == 0;
                bool? writeDefaultsAllOn = complete ? onCount == wdStates.Count : (bool?)null;
                bool? writeDefaultsConsistent = complete ? onCount == 0 || onCount == wdStates.Count : (bool?)null;
                var writeDefaultsStatus = equalsForParam.Count == 0 ? "no_states" : !complete ? "incomplete"
                    : onCount == 0 ? "all_off" : onCount == wdStates.Count ? "all_on" : "mixed";
                var clipWithOnObjectCount = wdStates.Count(state => state.onObjects != null && state.onObjects.Count > 0);
                var clipWithOffObjectCount = wdStates.Count(state => state.offObjects != null && state.offObjects.Count > 0);
                var animatedObjects = wdStates
                    .SelectMany(state => (state.onObjects ?? new List<string>()).Concat(state.offObjects ?? new List<string>()))
                    .Where(path => !string.IsNullOrWhiteSpace(path))
                    .Distinct(StringComparer.Ordinal)
                    .OrderBy(path => path, StringComparer.Ordinal)
                    .ToList();
                var hasSelectableOutfitObject = clipWithOnObjectCount > 0;
                var namedToggles = togglesForParam
                    .Where(toggle => !string.IsNullOrWhiteSpace(toggle.menuName))
                    .ToList();
                var allNamedTogglesLookDisableOnly = namedToggles.Count > 0
                    && namedToggles.All(toggle => LooksLikeDisableOnlyControl(toggle.menuName));

                var strongNameHasKeyword = HasWardrobeKeyword(param.name)
                    || (layer != null && HasWardrobeKeyword(layer.name));
                var menuHasKeyword = togglesForParam.Any(toggle => HasWardrobeKeyword(toggle.menuName) || HasWardrobeKeyword(toggle.menuPath));
                var nameHasKeyword = strongNameHasKeyword || menuHasKeyword;

                var signals = new List<string>();
                var confidence = 0f;
                if (values.Count >= 2 && togglesForParam.Count >= 2)
                {
                    confidence += 0.4f;
                    signals.Add("multiple menu toggles share this int with distinct values");
                }
                var anyStateEqualsForParam = equalsForParam
                    .Where(equals => equals.transitionType == "any_state")
                    .ToList();
                var ordinaryEqualsForParam = equalsForParam
                    .Where(equals => equals.transitionType == "state")
                    .ToList();
                var hasAdditionalConditions = equalsForParam.Any(equals => equals.conditionCount > 1);
                var ambiguousDestinationValues = equalsForParam
                    .GroupBy(equals => equals.value)
                    .Where(group => group.Select(equals => equals.destinationStatePath ?? "")
                        .Distinct(StringComparer.Ordinal).Count() > 1
                        || group.Any(equals => string.IsNullOrWhiteSpace(equals.destinationStatePath)
                            || !stateByPath.ContainsKey(equals.destinationStatePath)))
                    .Select(group => group.Key)
                    .OrderBy(value => value)
                    .ToList();
                var hasAmbiguousDestinations = ambiguousDestinationValues.Count > 0;
                if (equalsForParam.Count >= 2)
                {
                    confidence += 0.4f;
                    signals.Add(anyStateEqualsForParam.Count > 0
                        ? "FX layer has multiple Equals transitions on this int"
                        : "FX layer has multiple ordinary-state Equals transitions on this int");
                }
                if (ordinaryEqualsForParam.Count > 0)
                {
                    signals.Add("FX includes ordinary state transitions for this int");
                }
                if (hasAdditionalConditions)
                {
                    signals.Add("some FX transitions have additional AND conditions; exact context requires analysis");
                }
                if (hasAmbiguousDestinations)
                {
                    signals.Add("same value has multiple or unresolved FX destinations; all candidates require analysis");
                }
                if (hasToggles && hasFxLayer)
                {
                    confidence += 0.1f;
                    signals.Add("menu and FX agree on the same int parameter");
                }
                if (nameHasKeyword)
                {
                    confidence += 0.1f;
                    signals.Add("name/path contains a wardrobe keyword");
                }
                confidence = Mathf.Clamp01(confidence);
                var animatorEvidence = new
                {
                    fxTransitionCount = equalsForParam.Count,
                    anyStateTransitionCount = anyStateEqualsForParam.Count,
                    ordinaryTransitionCount = ordinaryEqualsForParam.Count,
                    hasAdditionalConditions,
                    hasAmbiguousDestinations,
                    analysisRequired = hasAdditionalConditions || hasAmbiguousDestinations,
                    ambiguousDestinationValues,
                    fxStateCount = wdStates.Count,
                    writeDefaultsOnCount = onCount,
                    writeDefaultsOffCount = wdStates.Count - onCount,
                    missingDestinationValues = missingDestinations,
                    clipWithOnObjectCount,
                    clipWithOffObjectCount,
                    animatedObjectCount = animatedObjects.Count,
                    animatedObjects,
                    hasSelectableOutfitObject
                };
                var menuEvidence = new
                {
                    menuToggleCount = togglesForParam.Count,
                    distinctValueCount = values.Count,
                    allNamedTogglesLookDisableOnly,
                    strongNameHasKeyword,
                    menuHasKeyword
                };

                var scanItem = new
                {
                    classification = "wardrobe",
                    parameterName = param.name,
                    parameterDefault = param.defaultValue,
                    parameterSaved = param.saved,
                    parameterNetworkSynced = param.networkSynced,
                    fxLayerName = layer?.name ?? "",
                    fxDefaultStateName = layer?.defaultStateName ?? "",
                    outfitCount = outfits.Count,
                    writeDefaultsStatus,
                    writeDefaultsAllOn,
                    writeDefaultsConsistent,
                    confidence,
                    signals,
                    animatorEvidence,
                    menuEvidence,
                    outfits
                };

                var rejectionReasons = new List<string>();
                if (!hasToggles)
                {
                    rejectionReasons.Add("missing menu toggle bound to this int parameter");
                }
                if (equalsForParam.Count == 0)
                {
                    rejectionReasons.Add("missing FX Any-State Equals binding for this int parameter");
                }
                if (hasAdditionalConditions)
                {
                    rejectionReasons.Add("FX Equals transitions include additional AND conditions; strict wardrobe closure is unsafe");
                }
                if (hasAmbiguousDestinations)
                {
                    rejectionReasons.Add("same value has multiple or unresolved FX destinations; strict wardrobe closure is unsafe");
                }
                if (values.Count < 2)
                {
                    rejectionReasons.Add("fewer than two int values were found");
                }
                if (!hasSelectableOutfitObject)
                {
                    rejectionReasons.Add("no FX clip turns an outfit object on; off-only toggles are not wardrobes");
                }
                if (allNamedTogglesLookDisableOnly)
                {
                    rejectionReasons.Add("menu controls look like disable/off toggles, not outfit choices");
                }

                var isStrictWardrobe = hasToggles
                    && hasFxLayer
                    && values.Count >= 2
                    && hasSelectableOutfitObject
                    && !hasAdditionalConditions
                    && !hasAmbiguousDestinations
                    && !allNamedTogglesLookDisableOnly;
                var isPossibleWardrobeCandidate = hasFxLayer
                    && values.Count >= 2
                    && (
                        hasSelectableOutfitObject
                        || strongNameHasKeyword
                        || (hasToggles && !allNamedTogglesLookDisableOnly)
                    );
                if (isStrictWardrobe)
                {
                    ranked.Add(new KeyValuePair<float, object>(confidence, scanItem));
                }
                else if (isPossibleWardrobeCandidate)
                {
                    wardrobeCandidates.Add(new
                    {
                        classification = "candidate",
                        writeDefaultsStatus,
                        writeDefaultsAllOn,
                        writeDefaultsConsistent,
                        parameterName = param.name,
                        parameterDefault = param.defaultValue,
                        parameterSaved = param.saved,
                        parameterNetworkSynced = param.networkSynced,
                        fxLayerName = layer?.name ?? "",
                        fxDefaultStateName = layer?.defaultStateName ?? "",
                        controlCount = outfits.Count,
                        confidence,
                        signals,
                        animatorEvidence,
                        menuEvidence,
                        rejectionReasons,
                        controls = outfits
                    });
                }
                else
                {
                    looseControls.Add(new
                    {
                        classification = "loose_control",
                        writeDefaultsStatus,
                        writeDefaultsAllOn,
                        writeDefaultsConsistent,
                        parameterName = param.name,
                        parameterDefault = param.defaultValue,
                        parameterSaved = param.saved,
                        parameterNetworkSynced = param.networkSynced,
                        fxLayerName = layer?.name ?? "",
                        fxDefaultStateName = layer?.defaultStateName ?? "",
                        controlCount = outfits.Count,
                        confidence,
                        signals,
                        animatorEvidence,
                        menuEvidence,
                        rejectionReasons,
                        controls = outfits
                    });
                }
            }

            return ranked
                .OrderByDescending(item => item.Key)
                .Select(item => item.Value)
                .ToList();
        }

        private static readonly string[] WardrobeKeywords =
        {
            "wardrobe", "outfit", "cloth", "clothes", "clothing", "dress", "costume", "wear",
            "衣柜", "衣装", "衣服", "服装", "服", "换装", "外套", "全脱", "脱"
        };

        private static bool HasWardrobeKeyword(string value)
        {
            if (string.IsNullOrWhiteSpace(value))
            {
                return false;
            }
            foreach (var keyword in WardrobeKeywords)
            {
                if (value.IndexOf(keyword, StringComparison.OrdinalIgnoreCase) >= 0)
                {
                    return true;
                }
            }
            return false;
        }

        private static bool LooksLikeDisableOnlyControl(string value)
        {
            if (string.IsNullOrWhiteSpace(value))
            {
                return false;
            }
            var text = value.Trim().ToLowerInvariant();
            return text == "off"
                || text.EndsWith(" off", StringComparison.Ordinal)
                || text.Contains("_off")
                || text.Contains("-off")
                || text.Contains(" off ")
                || text.Contains("hide")
                || text.Contains("disable")
                || text.Contains("remove");
        }

        // --- Shared helpers ----------------------------------------------------------

        private static VRCAvatarDescriptor ResolveAvatarDescriptor(string avatarPath)
        {
            return AvatarAuthoringCrudCore.ResolveAvatarDescriptor(avatarPath);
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

        private static string WriteJsonIfRequested(string outputPath, object payload)
        {
            if (string.IsNullOrWhiteSpace(outputPath))
            {
                return "";
            }

            var absolutePath = ResolveToAbsolutePath(outputPath);
            var directory = Path.GetDirectoryName(absolutePath);
            if (!string.IsNullOrEmpty(directory))
            {
                Directory.CreateDirectory(directory);
            }

            File.WriteAllText(
                absolutePath,
                JsonConvert.SerializeObject(payload, Formatting.Indented),
                Encoding.UTF8);
            AssetDatabase.Refresh();
            return absolutePath.Replace("\\", "/");
        }

        private static string ResolveToAbsolutePath(string requestedPath)
        {
            return VRCForgeOutputPathGuard.ResolveManagedProjectOutputPath(requestedPath, "Wardrobe scan");
        }

        private class ParamInfo
        {
            public string name;
            public int defaultValue;
            public bool saved;
            public bool networkSynced;
        }

        private class MenuToggle
        {
            public string menuName;
            public string menuPath;
            public string parameterName;
            public int value;
            public string controlType;
        }

        private class FxLayerInfo
        {
            public string name;
            public string defaultStateName;
            public List<FxState> states;
            public List<AnyStateEquals> anyStateEquals;
            public List<AnyStateEquals> stateEquals;
        }

        private class FxState
        {
            public string name;
            public string statePath;
            public string motionName;
            public string clipPath;
            public bool writeDefaults;
            public List<string> onObjects;
            public List<string> offObjects;
        }

        private class AnyStateEquals
        {
            public string stateName;
            public string destinationStatePath;
            public string parameter;
            public int value;
            public string sourceStateName;
            public string sourceStatePath;
            public string transitionType;
            public int conditionCount;
            public List<string> conditionParameters;
        }
    }
}
