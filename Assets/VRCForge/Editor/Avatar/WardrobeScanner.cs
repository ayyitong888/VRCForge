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
                var avatarPath = @params?["avatarPath"]?.ToString() ?? string.Empty;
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

                // Keep observations separate from the existing native wardrobe fingerprint.
                var activationAudit = fxLayers.SelectMany(layer => layer.states
                    .Where(state => state.activationCurves.Count > 0 && layer.anyStateEquals.Concat(layer.stateEquals)
                        .Any(transition => transition.destinationStatePath == state.statePath))
                    .Select(state => new
                    {
                        fxLayerName = layer.name, fxStatePath = state.statePath, state.clipPath,
                        state.stopTime, state.activationCurves
                    })).ToList();
                var modularMenuItemCount = descriptor.GetComponentsInChildren<Component>(true)
                    .Count(component => component != null &&
                        component.GetType().FullName == "nadena.dev.modular_avatar.core.ModularAvatarMenuItem");
                var scanScope = new
                {
                    includesTransitionConditions = true,
                    activationSummaryBasis = "onObjects and offObjects reflect the last key only. See activationAudit for changes.",
                    modularMenuItemCount,
                    nativeScanProvesAbsence = false,
                    menuEvidence = modularMenuItemCount > 0
                        ? "Modular Avatar Menu Items found. Confirm the merged menu and switching in Gesture Manager before deciding whether a wardrobe exists."
                        : "Unmerged modular menus can be absent from native parameters, menus and FX. An empty scan does not rule out a wardrobe."
                };
                var payload = new
                {
                    ok = true,
                    scanScope,
                    activationAudit,
                    avatarPath = avatarRootPath,
                    avatarName = descriptor.name,
                    fxControllerPath,
                    intParameterCount = intParameters.Count,
                    menuToggleCount = menuToggles.Count(toggle => toggle.controlType == "Toggle"),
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
                        scanScope,
                        activationAudit,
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
            var sourceLayers = controller.layers;
            for (var index = 0; index < sourceLayers.Length; index++)
            {
                var layer = sourceLayers[index];
                if (layer == null || layer.stateMachine == null)
                {
                    continue;
                }

                var info = new FxLayerInfo
                {
                    layerIndex = index,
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
                var info = new FxState
                {
                    name = state.name ?? "",
                    statePath = BuildStatePath(machinePath, index, state.name),
                    motionName = state.motion != null ? state.motion.name : "",
                    clipPath = clipPath,
                    writeDefaults = state.writeDefaultValues,
                    onObjects = new List<string>(),
                    offObjects = new List<string>()
                };
                ReadClipToggles(clip, info);
                sink.Add(info);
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
                        conditionParameters = conditionParameters,
                        conditions = conditions.Select(c => new { c.parameter, mode = c.mode.ToString(), c.threshold }).ToArray()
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
                            conditionParameters = conditionParameters,
                            conditions = conditions.Select(c => new { c.parameter, mode = c.mode.ToString(), c.threshold }).ToArray()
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

        private static void ReadClipToggles(AnimationClip clip, FxState state)
        {
            if (clip == null)
            {
                return;
            }

            state.stopTime = AnimationUtility.GetAnimationClipSettings(clip).stopTime;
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

                var keys = curve.keys;
                state.activationCurves.Add(new
                {
                    binding.path,
                    pattern = AnimationBindingReadSelection.ActivationPattern(keys, state.stopTime),
                    keys = keys.Select(key => new { key.time, key.value }).ToArray()
                });
                (keys[keys.Length - 1].value >= 0.5f ? state.onObjects : state.offObjects).Add(binding.path);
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
                var bindingsForParam = menuToggles
                    .Where(toggle => string.Equals(toggle.parameterName, param.name, StringComparison.Ordinal))
                    .ToList();

                var owners = fxLayers.SelectMany(owner => owner.anyStateEquals.Concat(owner.stateEquals)
                        .Where(transition => transition.parameter == param.name)
                        .Select(transition => new { transition, owner }))
                    .ToDictionary(pair => pair.transition, pair => pair.owner);
                var matchingLayers = owners.Values.Distinct().ToList();
                var layer = matchingLayers.Count == 1 ? matchingLayers[0] : null;
                var multipleLayers = matchingLayers.Count > 1;

                var togglesForParam = bindingsForParam.Where(item => item.controlType == "Toggle").ToList();
                var hasToggles = togglesForParam.Count > 0;
                var menuValues = togglesForParam
                    .Select(toggle => toggle.value)
                    .Distinct()
                    .OrderBy(value => value)
                    .ToList();
                var hasFxLayer = matchingLayers.Count > 0;
                if (bindingsForParam.Count == 0 && !hasFxLayer)
                {
                    continue; // this int param is not a wardrobe.
                }

                var equalsForParam = owners.Keys.ToList();
                var fxValues = equalsForParam
                    .Select(equals => equals.value)
                    .Distinct()
                    .OrderBy(value => value)
                    .ToList();
                var menuAndFxValuesMatch = menuValues.SequenceEqual(fxValues);

                // State paths are only unique within a layer, including identically named state machines.
                var stateByPath = matchingLayers.SelectMany(owner => owner.states
                        .Where(state => state != null && !string.IsNullOrWhiteSpace(state.statePath))
                        .Select(state => new { owner, state }))
                    .ToDictionary(pair => (pair.owner, pair.state.statePath), pair => pair.state);
                FxState Destination(AnyStateEquals transition) =>
                    stateByPath.TryGetValue((owners[transition], transition.destinationStatePath), out var found)
                        ? found : null;

                var values = new SortedSet<int>();
                foreach (var toggle in bindingsForParam)
                {
                    values.Add(toggle.value);
                }
                foreach (var equals in equalsForParam)
                {
                    values.Add(equals.value);
                }

                var outfits = new List<object>();
                var valuesWithActivationCurves = new List<int>();
                var hasSelectableOutfitObject = false;
                var missingDestinations = new List<int>();
                var ambiguousDestinationValues = new List<int>();
                foreach (var value in values)
                {
                    var toggle = bindingsForParam.FirstOrDefault(item => item.value == value);
                    var menuEntries = bindingsForParam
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
                    var destinations = equalsForValue.Select(Destination).Distinct().ToList();
                    var unresolved = destinations.Contains(null);
                    if (unresolved || equalsForValue.Count == 0) missingDestinations.Add(value);
                    if (unresolved || destinations.Count > 1) ambiguousDestinationValues.Add(value);
                    var state = destinations.Count == 1 ? destinations[0] : null;
                    var equals = state == null ? null : equalsForValue[0];
                    var fxCandidates = equalsForValue.Select(item =>
                    {
                        var candidateState = Destination(item);
                        return new
                        {
                            fxLayerIndex = owners[item].layerIndex,
                            fxLayerName = owners[item].name,
                            fxSourceStatePath = item.sourceStatePath ?? "",
                            conditions = item.conditions,
                            onObjects = candidateState?.onObjects,
                            offObjects = candidateState?.offObjects,
                            activationCurves = candidateState?.activationCurves,
                            stopTime = candidateState?.stopTime,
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

                    if (menuValues.Contains(value) && (onObjects.Count > 0 || offObjects.Count > 0))
                    {
                        valuesWithActivationCurves.Add(value);
                        hasSelectableOutfitObject |= onObjects.Count > 0;
                    }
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

                var wdStates = equalsForParam.Select(Destination).Where(state => state != null).Distinct().ToList();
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
                var everyMenuValueHasActivationCurve = hasToggles && menuValues.Count == valuesWithActivationCurves.Count;
                var signals = new List<string>();
                // Report coverage of the actual menu values, independent of naming and order.
                var confidence = hasToggles ? (float)valuesWithActivationCurves.Count / menuValues.Count : 0f;
                if (menuValues.Count >= 2)
                {
                    signals.Add("menu toggles bind this int parameter to multiple discrete values");
                }
                var anyStateEqualsForParam = equalsForParam
                    .Where(equals => equals.transitionType == "any_state")
                    .ToList();
                var ordinaryEqualsForParam = equalsForParam
                    .Where(equals => equals.transitionType == "state")
                    .ToList();
                var hasAdditionalConditions = equalsForParam.Any(equals => equals.conditionCount > 1);
                var hasAmbiguousDestinations = ambiguousDestinationValues.Count > 0;
                if (equalsForParam.Count >= 2)
                {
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
                    signals.Add("menu and FX reference the same int parameter");
                }
                if (menuAndFxValuesMatch && menuValues.Count > 0)
                {
                    signals.Add("menu discrete values exactly match FX Equals values");
                }
                else if (hasToggles && hasFxLayer)
                {
                    signals.Add("menu discrete values do not exactly match FX Equals values");
                }
                var animatorEvidence = new
                {
                    matchingFxLayers = matchingLayers.Select(item => new { item.layerIndex, item.name, item.defaultStateName }).ToArray(),
                    multipleLayers,
                    fxTransitionCount = equalsForParam.Count,
                    anyStateTransitionCount = anyStateEqualsForParam.Count,
                    ordinaryTransitionCount = ordinaryEqualsForParam.Count,
                    hasAdditionalConditions,
                    hasAmbiguousDestinations,
                    analysisRequired = multipleLayers || hasAdditionalConditions || hasAmbiguousDestinations,
                    ambiguousDestinationValues,
                    fxStateCount = wdStates.Count,
                    writeDefaultsOnCount = onCount,
                    writeDefaultsOffCount = wdStates.Count - onCount,
                    missingDestinationValues = missingDestinations,
                    clipWithOnObjectCount,
                    clipWithOffObjectCount,
                    animatedObjectCount = animatedObjects.Count,
                    animatedObjects,
                    hasSelectableOutfitObject,
                    valuesWithActivationCurves,
                    everyMenuValueHasActivationCurve
                };
                var menuEvidence = new
                {
                    menuToggleCount = togglesForParam.Count,
                    menuDistinctValueCount = menuValues.Count,
                    menuValues,
                    distinctValueCount = values.Count,
                    fxEqualsValueCount = fxValues.Count,
                    fxEqualsValues = fxValues,
                    menuAndFxValuesMatch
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
                if (multipleLayers)
                    rejectionReasons.Add("Multiple FX layers match this Int. The wardrobe write target is ambiguous.");
                if (!hasToggles)
                {
                    rejectionReasons.Add("missing menu toggle bound to this int parameter");
                }
                if (equalsForParam.Count == 0)
                {
                    rejectionReasons.Add("missing FX Equals binding for this int parameter");
                }
                if (hasAdditionalConditions)
                {
                    rejectionReasons.Add("FX Equals transitions include additional AND conditions; strict wardrobe closure is unsafe");
                }
                if (hasAmbiguousDestinations)
                {
                    rejectionReasons.Add("same value has multiple or unresolved FX destinations; strict wardrobe closure is unsafe");
                }
                if (menuValues.Count < 2)
                {
                    rejectionReasons.Add("fewer than two distinct menu values were found");
                }
                if (missingDestinations.Count > 0)
                {
                    rejectionReasons.Add("one or more menu/FX values have no resolved FX destination state");
                }
                if (!hasSelectableOutfitObject)
                {
                    rejectionReasons.Add("no resolved menu value has an FX clip that activates a scene object");
                }
                if (!everyMenuValueHasActivationCurve)
                {
                    rejectionReasons.Add("one or more menu values have no resolved FX clip activation curve");
                }
                var isStrictWardrobe = !multipleLayers && menuValues.Count >= 2
                    && hasSelectableOutfitObject
                    && everyMenuValueHasActivationCurve
                    && !hasAdditionalConditions
                    && !hasAmbiguousDestinations;
                var isPossibleWardrobeCandidate = hasFxLayer && values.Count >= 2
                    && (clipWithOnObjectCount > 0 || hasToggles);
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
            public int layerIndex;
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
            public float stopTime;
            public List<object> activationCurves = new List<object>();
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
            public object[] conditions;
        }
    }
}
