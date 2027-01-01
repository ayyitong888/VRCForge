using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.Animations;
using UnityEngine;
using VRC.SDK3.Avatars.Components;
using VRC.SDK3.Avatars.ScriptableObjects;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    // Adds one outfit to an EXISTING VRChat "int-exclusive wardrobe", the write
    // counterpart of WardrobeScanner. It reconciles the same native triangle the
    // scanner reads (Int parameter + menu toggle values + FX Any-State Equals N),
    // then performs an additive edit:
    //   - assigns the next free int value N,
    //   - sets the supplied new objects' scene defaults from the Int default,
    //     preserving existing objects' scene state,
    //   - authors one clip that turns the new objects ON and "strips" the other
    //     outfits' objects OFF (default off-set = union of sibling on-objects),
    //   - adds an FX state (Write Defaults matched to the wardrobe convention) to
    //     the wardrobe layer with an Any State -> state transition gated Equals N,
    //   - adds a menu Toggle control bound to the int with value N (overflowing to
    //     a nested SubMenu under the wardrobe menu when the home menu is full).
    // Existing states also need a way to leave the new outfit with Write Defaults off.
    // Fill only unbound paths, leaving the author's existing curves untouched.
    [VRCForgeCommand(
        toolId: "vrc_add_wardrobe_outfit",
        PreviewMode = VRCForgePreviewMode.Explicit,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = AvatarCommandDescriptions.AddWardrobeOutfit
    )]
    public static class WardrobeOutfitWriter
    {
        public const string ToolName = "vrc_add_wardrobe_outfit";
        public class Parameters
        {
            [VRCForgeInput("Avatar root path; empty is allowed only when the descriptor selection is unambiguous.", IsRequired = false)]
            public string avatarPath { get; set; } = "";
            [VRCForgeInput("Existing Int wardrobe parameter name.", IsRequired = true)]
            public string parameterName { get; set; } = "";
            [VRCForgeInput("Display name for the new outfit.", IsRequired = true)]
            public string outfitName { get; set; } = "";
            [VRCForgeInput("Avatar-relative scene object paths that are active for the new outfit.", IsRequired = true)]
            public string[] objectPaths { get; set; } = new string[0];
            [VRCForgeInput("Optional avatar-relative paths that the outfit clip explicitly turns off.", IsRequired = false)]
            public string[] offObjectPaths { get; set; } = new string[0];
            [VRCForgeInput("Report the authoring plan without modifying assets or the scene.", IsRequired = false)]
            public bool? preview { get; set; } = false;
            [VRCForgeInput("Create a matching expression-menu toggle when capacity permits.", IsRequired = false)]
            public bool? addMenuToggle { get; set; } = true;
            [VRCForgeInput("Set only objectPaths active when this new outfit is the Int default, otherwise inactive. False preserves all scene active states. Existing objects are never realigned.", IsRequired = false)]
            public bool? setObjectsDefaultOff { get; set; } = true;
            [VRCForgeInput("Permit a nested submenu when the menu is full.", IsRequired = false)]
            public bool? subMenuOverflow { get; set; } = true;
            [VRCForgeInput("Submenu name used for overflow controls.", IsRequired = false)]
            public string subMenuName { get; set; } = "Wardrobe";
            [VRCForgeInput("Assets-relative directory for the generated animation clip.", IsRequired = false)]
            public string clipOutputDir { get; set; } = "";
            [VRCForgeInput("GlobalObjectId returned by the preceding write.", IsRequired = false)]
            public string targetGlobalObjectId { get; set; } = "";
            [VRCForgeInput("Optional explicit unused Int value for the new outfit.", IsRequired = false)]
            public int? value { get; set; }
            [VRCForgeInput("Optional assigned-value assertion from the approved plan.", IsRequired = false)]
            public int? expectedAssignedValue { get; set; }
            [VRCForgeInput("Optional Write Defaults setting; defaults to the existing wardrobe convention.", IsRequired = false)]
            public bool? writeDefaults { get; set; }
            [VRCForgeInput("Exact checkpointAssetPaths returned by the approved preview.", IsRequired = false)]
            public string[] expectedCheckpointAssetPaths { get; set; } = new string[0];
            [VRCForgeInput("Missing active-state bindings and values from the approved preview, by clip path.", IsRequired = false)]
            public JObject expectedExistingClipChanges { get; set; }
        }

        public static object HandleCommand(JObject @params)
        {
            var mutationStarted = false;
            var recoveryAvatarPath = "";
            var recoveryParameterName = "";
            var recoveryClipPath = "";
            var receipts = new List<TransactionReceipt>();
            var transactionHandle = "";
            try
            {
                @params = @params ?? new JObject();
                var avatarPath = @params["avatarPath"]?.ToString() ?? string.Empty;
                var parameterName = (@params["parameterName"]?.ToString() ?? string.Empty).Trim();
                var outfitName = (@params["outfitName"]?.ToString() ?? @params["displayName"]?.ToString() ?? string.Empty).Trim();
                var preview = @params["preview"] != null && @params["preview"].ToObject<bool>();
                var addMenuToggle = @params["addMenuToggle"] == null || @params["addMenuToggle"].ToObject<bool>();
                var setObjectsDefaultOff = @params["setObjectsDefaultOff"] == null || @params["setObjectsDefaultOff"].ToObject<bool>();
                var subMenuOverflow = @params["subMenuOverflow"] == null || @params["subMenuOverflow"].ToObject<bool>();
                var subMenuName = (@params["subMenuName"]?.ToString() ?? "Wardrobe").Trim();
                var targetGlobalObjectId = (@params["targetGlobalObjectId"]?.ToString() ?? string.Empty).Trim();
                var expectedCheckpointAssetPaths = @params["expectedCheckpointAssetPaths"]?.ToObject<string[]>();

                if (string.IsNullOrWhiteSpace(parameterName))
                {
                    return VRCForgeToolResult.Failed("Missing required parameter: parameterName (the existing int wardrobe parameter to add to).");
                }
                if (string.IsNullOrWhiteSpace(outfitName))
                {
                    return VRCForgeToolResult.Failed("Missing required parameter: outfitName (display name for the new outfit).");
                }

                var objectInputs = ReadStringArray(@params, "objectPaths", "onObjectPaths");
                if (objectInputs.Count == 0)
                {
                    return VRCForgeToolResult.Failed("Missing required parameter: objectPaths (the new outfit's scene objects to turn on).");
                }
                var explicitOffInputs = ReadStringArray(@params, "offObjectPaths");

                var descriptor = ResolveAvatarDescriptor(avatarPath);
                var clipDir = GeneratedAssetPaths.ResolveDirectory(@params["clipOutputDir"]?.ToString(), descriptor.name, GeneratedAssetPaths.Animations, "Wardrobe");
                var menuAssetDir = GeneratedAssetPaths.ResolveDirectory("", descriptor.name, GeneratedAssetPaths.Menus, "Wardrobe");
                var avatarRoot = descriptor.transform;
                var avatarRootPath = GetTransformPath(avatarRoot);
                recoveryAvatarPath = avatarRootPath;
                recoveryParameterName = parameterName;
                // 1. Validate the parameter is an existing Int expression parameter.
                var parametersAsset = descriptor.expressionParameters;
                if (parametersAsset == null || parametersAsset.parameters == null)
                {
                    return VRCForgeToolResult.Failed("Avatar has no VRCExpressionParameters; cannot resolve the wardrobe int parameter.");
                }
                var intParam = parametersAsset.parameters.FirstOrDefault(p =>
                    p != null && p.name == parameterName && p.valueType == VRCExpressionParameters.ValueType.Int);
                if (intParam == null)
                {
                    return VRCForgeToolResult.Failed(
                        $"Parameter '{parameterName}' is not an existing Int expression parameter. " +
                        "This tool adds to an EXISTING int-exclusive wardrobe; build the wardrobe first.");
                }

                // 2. Locate the wardrobe FX layer (Any State -> state Equals <param>).
                var fxController = GetFxController(descriptor);
                if (fxController == null)
                {
                    return VRCForgeToolResult.Failed("No FX AnimatorController found on the avatar.");
                }
                var fxControllerPath = AssetDatabase.GetAssetPath(fxController);
                var wardrobeLayerIndex = FindWardrobeLayerIndex(fxController, parameterName);
                if (wardrobeLayerIndex < 0)
                {
                    return VRCForgeToolResult.Failed(
                        $"No FX layer has an Any-State 'Equals' transition on '{parameterName}'. " +
                        "This tool adds to an EXISTING int-exclusive wardrobe layer; none was found for this parameter.");
                }
                var wardrobeLayer = fxController.layers[wardrobeLayerIndex];
                var wardrobeMachine = wardrobeLayer.stateMachine;

                // 3. Reconcile existing outfits: values, sibling on-objects, WD convention.
                var existingEquals = new List<EqualsInfo>();
                CollectAnyStateEquals(wardrobeMachine, parameterName, existingEquals);
                var stateByName = new Dictionary<string, AnimatorState>();
                CollectStatesByName(wardrobeMachine, stateByName);

                var existingValues = new SortedSet<int>();
                var siblingOnObjects = new HashSet<string>(StringComparer.Ordinal);
                var existingClips = new HashSet<AnimationClip>();
                var uneditableExistingStates = new List<object>();
                var skippedExistingClips = new List<object>();
                var wdFlags = new List<bool>();
                foreach (var eq in existingEquals)
                {
                    existingValues.Add(eq.value);
                    if (stateByName.TryGetValue(eq.stateName, out var st) && st != null)
                    {
                        wdFlags.Add(st.writeDefaultValues);
                        var existingClip = st.motion as AnimationClip;
                        if (existingClip == null)
                        {
                            uneditableExistingStates.Add(new { stateName = st.name, eq.value,
                                reason = st.motion == null ? "empty_state" : "non_clip_motion",
                                motionType = st.motion?.GetType().Name });
                            continue;
                        }
                        existingClips.Add(existingClip);
                        foreach (var on in ReadClipOnObjects(existingClip))
                        {
                            siblingOnObjects.Add(on);
                        }
                    }
                }

                var menuToggles = new List<MenuToggleRef>();
                CollectMenuToggles(descriptor.expressionsMenu, null, "", parameterName, menuToggles, new HashSet<int>(), 0);
                foreach (var mt in menuToggles)
                {
                    existingValues.Add(mt.value);
                }

                bool? writeDefaultsConsistent = wdFlags.Count == 0 ? (bool?)null : wdFlags.All(f => f == wdFlags[0]);
                var wardrobeWriteDefaults = AnimatorWriteDefaults.GetLayerConvention(wardrobeLayer);
                var newWriteDefaults = AnimatorWriteDefaults.Resolve(fxController, wardrobeLayer, @params.Value<bool?>("writeDefaults"), avatar: descriptor);

                // 4. Assign the new int value.
                int newValue;
                if (@params["value"] != null)
                {
                    newValue = @params["value"].ToObject<int>();
                    if (existingValues.Contains(newValue))
                    {
                        return VRCForgeToolResult.Failed($"Requested value {newValue} already exists in wardrobe '{parameterName}'.");
                    }
                }
                else
                {
                    newValue = (existingValues.Count > 0 ? existingValues.Max() : 0) + 1;
                }
                if (@params["expectedAssignedValue"] != null
                    && newValue != @params["expectedAssignedValue"].ToObject<int>())
                {
                    return VRCForgeToolResult.Failed("Wardrobe assigned value drifted from the approved expectation.");
                }

                // 5. Resolve the new outfit objects to avatar-root-relative binding paths.
                var onObjects = new List<string>();
                var resolvedTargets = new List<Transform>();
                var objectGlobalObjectIds = new List<string>();
                var unresolved = new List<string>();
                foreach (var input in objectInputs)
                {
                    var t = ResolveUnderRoot(avatarRoot, input);
                    if (t == null)
                    {
                        unresolved.Add(input);
                        continue;
                    }
                    var rel = RelativePath(avatarRoot, t);
                    if (!onObjects.Contains(rel))
                    {
                        onObjects.Add(rel);
                        resolvedTargets.Add(t);
                        objectGlobalObjectIds.Add(GlobalObjectId.GetGlobalObjectIdSlow(t.gameObject).ToString());
                    }
                }
                if (unresolved.Count > 0)
                {
                    return VRCForgeToolResult.Failed(
                        "Could not resolve these object path(s) under the avatar '" + descriptor.name + "': " +
                        string.Join(", ", unresolved) + ". Use a path relative to the avatar root or a unique object name.");
                }

                // 6. Compute the off-set (strip the other outfits' clothes). Default =
                //    union of sibling on-objects, minus the new outfit's own objects.
                List<string> offObjects;
                if (explicitOffInputs.Count > 0)
                {
                    offObjects = new List<string>();
                    var offUnresolved = new List<string>();
                    foreach (var input in explicitOffInputs)
                    {
                        var t = ResolveUnderRoot(avatarRoot, input);
                        if (t == null) { offUnresolved.Add(input); continue; }
                        var rel = RelativePath(avatarRoot, t);
                        if (!offObjects.Contains(rel) && !onObjects.Contains(rel)) offObjects.Add(rel);
                    }
                    if (offUnresolved.Count > 0)
                    {
                        return VRCForgeToolResult.Failed(
                            "Could not resolve these offObjectPaths under the avatar: " + string.Join(", ", offUnresolved) + ".");
                    }
                }
                else
                {
                    offObjects = siblingOnObjects.Where(p => !onObjects.Contains(p)).OrderBy(p => p, StringComparer.Ordinal).ToList();
                }

                // An existing clip's ON binding does not grant scene ownership:
                // it may target a shared body or a separately controlled part.
                // Only the supplied new outfit objects are in this scene edit.
                var wardrobeDefaultValue = Mathf.RoundToInt(intParam.defaultValue);
                var defaultWardrobeStateNames = existingEquals
                    .Where(item => item != null && item.value == wardrobeDefaultValue)
                    .Select(item => item.stateName ?? "")
                    .Where(name => !string.IsNullOrWhiteSpace(name))
                    .Distinct(StringComparer.Ordinal)
                    .OrderBy(name => name, StringComparer.Ordinal)
                    .ToArray();
                var sceneDefaultActiveByPath = setObjectsDefaultOff
                    ? BuildSceneDefaultActiveStates(
                        wardrobeDefaultValue, newValue, onObjects)
                    : new Dictionary<string, bool>(StringComparer.Ordinal);
                var sceneDefaultChanges = new Dictionary<string, Transform>(StringComparer.Ordinal);
                foreach (var desired in sceneDefaultActiveByPath)
                {
                    var target = ResolveUnderRoot(avatarRoot, desired.Key);
                    if (target != null && target != avatarRoot && target.gameObject.activeSelf != desired.Value)
                        sceneDefaultChanges[desired.Key] = target;
                }

                var stateName = MakeUniqueStateName(stateByName, Sanitize(outfitName, "Outfit"));
                var clipFileName = $"{Sanitize(descriptor.name, "Avatar")}_{Sanitize(parameterName, "Wardrobe")}_{stateName}.anim";
                var clipPath = GeneratedAssetPaths.UniqueAssetPath($"{clipDir}/{clipFileName}");
                recoveryClipPath = clipPath;

                // Plan menu placement (read-only resolution).
                var menuPlan = PlanMenuPlacement(descriptor.expressionsMenu, parameterName, menuToggles, subMenuOverflow, subMenuName);
                var menuAssetPath = addMenuToggle && menuPlan.createsSubMenu
                    ? GeneratedAssetPaths.UniqueAssetPath($"{menuAssetDir}/{Sanitize(subMenuName, "Wardrobe")}_SubMenu.asset") : "";

                var missingSceneBaselinePaths = new List<string>();
                var warnings = new List<string>();
                if (writeDefaultsConsistent == false)
                {
                    warnings.Add("Existing wardrobe states have inconsistent Write Defaults; new state uses " + newWriteDefaults + ". Verify exclusivity in-editor.");
                }
                if (addMenuToggle && menuPlan.menu == null)
                {
                    warnings.Add("Menu is full and SubMenu overflow is disabled; no menu toggle will be added (FX/parameter still wired).");
                }

                // Restore an explicitly hidden, previously unbound original part to
                // its actual scene baseline. Never infer ON from a name or a missing curve.
                var restore = onObjects.ToDictionary(path => path, _ => false, StringComparer.Ordinal);
                foreach (var path in offObjects)
                {
                    var target = ResolveUnderRoot(avatarRoot, path);
                    if (target != null && RelativePath(avatarRoot, target) == path)
                        restore[path] = target.gameObject.activeSelf;
                    else
                    {
                        missingSceneBaselinePaths.Add(path);
                        warnings.Add("No scene baseline for existing binding: " + path);
                    }
                }
                var existingClipChanges = PlanExistingClipChanges(existingClips, restore, skippedExistingClips);
                if (uneditableExistingStates.Count != 0 || skippedExistingClips.Count != 0)
                    warnings.Add("Some existing states could not receive missing activation curves. Switching back to those states is unverified.");
                var checkpointPaths = new List<string> { fxControllerPath, clipPath };
                checkpointPaths.AddRange(existingClipChanges.Keys);
                if (addMenuToggle)
                {
                    checkpointPaths.AddRange(ExpressionWritePersistence.Capture(descriptor.expressionsMenu).Keys);
                    if (!string.IsNullOrWhiteSpace(menuAssetPath)) checkpointPaths.Add(menuAssetPath);
                }
                if (sceneDefaultChanges.Count > 0)
                {
                    checkpointPaths.Add(descriptor.gameObject.scene.path);
                }
                var checkpointAssetPaths = AnimatorControllerAssets.CheckpointAssetPaths(checkpointPaths);

                var plan = new
                {
                    action = "add_wardrobe_outfit",
                    avatarPath = avatarRootPath,
                    avatarName = descriptor.name,
                    parameterName,
                    outfitName,
                    value = newValue,
                    fxControllerPath,
                    fxLayerName = wardrobeLayer.name,
                    fxStateName = stateName,
                    clipPath,
                    writeDefaults = newWriteDefaults,
                    wardrobeWriteDefaults,
                    writeDefaultsConsistent,
                    wardrobeDefaultValue,
                    defaultWardrobeStateNames,
                    onObjects,
                    objectGlobalObjectIds,
                    offObjects,
                    existingClipChanges,
                    uneditableExistingStates,
                    skippedExistingClips,
                    setObjectsDefaultOff,
                    sceneDefaultActiveByPath,
                    addMenuToggle = addMenuToggle && menuPlan.menu != null,
                    menuPath = addMenuToggle && menuPlan.menu != null ? AssetDatabase.GetAssetPath(menuPlan.menu) : "",
                    menuPathDisplay = menuPlan.menuPathDisplay,
                    menuAssetDir,
                    menuAssetPath,
                    menuOverflowToSubMenu = menuPlan.createsSubMenu,
                    checkpointAssetPaths,
                    existingOutfitCount = existingValues.Count,
                    missingSceneBaselinePaths,
                    warnings
                };

                if (preview)
                {
                    return VRCForgeToolResult.Completed(
                        $"Preview: would add outfit '{outfitName}' as value {newValue} to wardrobe '{parameterName}' on '{descriptor.name}'.",
                        new
                        {
                            ok = true,
                            preview = true,
                            plan
                        });
                }

                AnimatorControllerAssets.RequireExpectedCheckpointAssetPaths(
                    checkpointAssetPaths, expectedCheckpointAssetPaths);
                if ((existingClipChanges.Count > 0 || @params["expectedExistingClipChanges"] != null) &&
                    !JToken.DeepEquals(@params["expectedExistingClipChanges"], JObject.FromObject(existingClipChanges)))
                    return VRCForgeToolResult.TargetChanged("Existing wardrobe clip changes differ from the approved preview.");

                // ---- APPLY -------------------------------------------------------
                transactionHandle = $"{avatarRootPath}|{parameterName}";
                var sceneReceipts = new Dictionary<string, TransactionReceipt>(StringComparer.Ordinal);
                var sceneObjectIds = new Dictionary<string, ulong>(StringComparer.Ordinal);
                var prefabObjectIds = new Dictionary<string, PrefabSceneDefaultIdentity>(StringComparer.Ordinal);
                if (sceneDefaultChanges.Count > 0)
                {
                    foreach (var target in sceneDefaultChanges)
                    {
                        var targetTransform = target.Value;
                        var targetPath = target.Key;
                        var sceneGuid = AssetDatabase.AssetPathToGUID(descriptor.gameObject.scene.path);
                        if (PrefabUtility.IsPartOfPrefabInstance(targetTransform.gameObject))
                        {
                            var instanceRoot = PrefabUtility.GetNearestPrefabInstanceRoot(targetTransform.gameObject);
                            var sourceObject = PrefabUtility.GetCorrespondingObjectFromSource(targetTransform.gameObject) as GameObject;
                            var instanceId = GlobalObjectId.GetGlobalObjectIdSlow(instanceRoot);
                            if (instanceRoot == null || sourceObject == null || instanceId.identifierType != 2
                                || instanceId.targetPrefabId == 0
                                || !string.Equals(instanceId.assetGUID.ToString(), sceneGuid, StringComparison.OrdinalIgnoreCase)
                                || !AssetDatabase.TryGetGUIDAndLocalFileIdentifier(sourceObject, out var sourceGuid, out long sourceFileId)
                                || !string.Equals(sourceGuid, AssetDatabase.AssetPathToGUID(AssetDatabase.GetAssetPath(sourceObject)), StringComparison.OrdinalIgnoreCase))
                                throw new InvalidOperationException("Wardrobe prefab scene target has no stable instance/source identity.");
                            prefabObjectIds[targetPath] = new PrefabSceneDefaultIdentity
                            {
                                instanceRootFileId = instanceId.targetPrefabId,
                                sourceFileId = sourceFileId,
                                sourceGuid = sourceGuid
                            };
                        }
                        else
                        {
                            var sceneObjectId = GlobalObjectId.GetGlobalObjectIdSlow(targetTransform.gameObject);
                            if (sceneObjectId.identifierType != 2 || sceneObjectId.targetObjectId == 0
                                || !string.Equals(sceneObjectId.assetGUID.ToString(), sceneGuid, StringComparison.OrdinalIgnoreCase))
                                throw new InvalidOperationException("Wardrobe scene default target has no stable scene object identity.");
                            sceneObjectIds[targetPath] = sceneObjectId.targetObjectId;
                        }
                        var receipt = new TransactionReceipt
                        {
                            Asset = $"scene:{targetPath}",
                            Before = new { activeSelf = targetTransform.gameObject.activeSelf }
                        };
                        receipts.Add(receipt);
                        sceneReceipts[targetPath] = receipt;
                    }
                }
                var clipReceipt = new TransactionReceipt
                {
                    Asset = clipPath,
                    Before = new { exists = AssetDatabase.LoadAssetAtPath<AnimationClip>(clipPath) != null }
                };
                receipts.Add(clipReceipt);
                var controllerReceipt = new TransactionReceipt
                {
                    Asset = fxControllerPath,
                    Before = DescribeAsset(fxController)
                };
                receipts.Add(controllerReceipt);
                TransactionReceipt menuReceipt = null;
                var rootMenuPath = AssetDatabase.GetAssetPath(descriptor.expressionsMenu);
                if (addMenuToggle && descriptor.expressionsMenu != null)
                {
                    menuReceipt = new TransactionReceipt
                    {
                        Asset = rootMenuPath,
                        Before = DescribeAsset(descriptor.expressionsMenu)
                    };
                    receipts.Add(menuReceipt);
                }
                var controllerBefore = ExpressionWritePersistence.Capture(fxController);
                var menuBefore = addMenuToggle && descriptor.expressionsMenu != null
                    ? ExpressionWritePersistence.Capture(descriptor.expressionsMenu) : null;
                var affectedClips = existingClipChanges.Keys.Select(AssetDatabase.LoadAssetAtPath<AnimationClip>).ToArray();
                var saveScope = new WardrobeAssetSaveScope(new UnityEngine.Object[]
                    { fxController, addMenuToggle ? descriptor.expressionsMenu : null }.Concat(affectedClips).ToArray());
                var sceneSaveScope = new WardrobeSceneSaveScope(
                    sceneDefaultChanges.Count > 0
                        ? descriptor.gameObject : null);
                if (!string.IsNullOrEmpty(targetGlobalObjectId)
                    && (resolvedTargets.Count != 1 || !VRCForgeApprovedObjectReceipt.Matches(targetGlobalObjectId, resolvedTargets[0].gameObject)))
                    return VRCForgeToolResult.TargetChanged("The outfit instance changed before wardrobe editing.");
                mutationStarted = true;
                AvatarAuthoringCrudCore.EnsureAssetFolder(clipDir);
                Undo.IncrementCurrentGroup();
                var undoGroup = Undo.GetCurrentGroup();
                Undo.SetCurrentGroupName($"VRCForge: Add Wardrobe Outfit '{outfitName}'");

                // a. Apply the exact managed wardrobe scene defaults from the preview.
                if (sceneDefaultChanges.Count > 0)
                {
                    foreach (var item in sceneDefaultChanges)
                    {
                        var go = item.Value.gameObject;
                        var desiredActive = sceneDefaultActiveByPath[item.Key];
                        Undo.RecordObject(go, "Set wardrobe scene default state");
                        go.SetActive(desiredActive);
                        if (PrefabUtility.IsPartOfPrefabInstance(go))
                            PrefabUtility.RecordPrefabInstancePropertyModifications(go);
                        var objectPath = item.Key;
                        if (sceneReceipts.TryGetValue(objectPath, out var sceneReceipt))
                        {
                            sceneReceipt.After = new { activeSelf = go.activeSelf };
                            sceneReceipt.Status = "pending_verification";
                        }
                        EditorUtility.SetDirty(go);
                    }
                }

                // b. Author the toggle clip.
                var clip = new AnimationClip { name = Path.GetFileNameWithoutExtension(clipFileName) };
                foreach (var path in onObjects)
                {
                    AnimationUtility.SetEditorCurve(
                        clip,
                        new EditorCurveBinding { path = path, type = typeof(GameObject), propertyName = "m_IsActive" },
                        AnimationCurve.Constant(0f, 0f, 1f));
                }
                foreach (var path in offObjects)
                {
                    AnimationUtility.SetEditorCurve(
                        clip,
                        new EditorCurveBinding { path = path, type = typeof(GameObject), propertyName = "m_IsActive" },
                        AnimationCurve.Constant(0f, 0f, 0f));
                }
                AssetDatabase.CreateAsset(clip, clipPath);
                var createdClipPath = AssetDatabase.GetAssetPath(clip);
                clipReceipt.Asset = createdClipPath;
                clipReceipt.After = DescribeAsset(clip);
                clipReceipt.Status = "pending_verification";

                var existingReceipts = new Dictionary<string, TransactionReceipt>(StringComparer.Ordinal);
                var expectedCurves = new Dictionary<string, Dictionary<string, AnimationCurve>>(StringComparer.Ordinal);
                foreach (var affected in affectedClips)
                {
                    var path = AssetDatabase.GetAssetPath(affected);
                    var changes = existingClipChanges[path];
                    var receipt = new TransactionReceipt
                    {
                        Asset = path, Before = new { missingBindings = changes.Keys.ToArray() },
                        Status = "pending_verification"
                    };
                    receipts.Add(receipt);
                    existingReceipts.Add(path, receipt);
                    Undo.RegisterCompleteObjectUndo(affected, "Complete wardrobe switching curves");
                    foreach (var change in changes)
                    {
                        var binding = EditorCurveBinding.FloatCurve(change.Key, typeof(GameObject), "m_IsActive");
                        AnimationUtility.SetEditorCurve(affected, binding, AnimationCurve.Constant(0f, 0f, change.Value ? 1f : 0f));
                    }
                    EditorUtility.SetDirty(affected);
                    expectedCurves[path] = changes.GroupBy(change => change.Value)
                        .SelectMany(group => WardrobeToggleReadback.CaptureActiveCurves(affected, group.Select(item => item.Key), group.Key))
                        .ToDictionary(pair => pair.Key, pair => pair.Value, StringComparer.Ordinal);
                }

                // c. Add the FX state + Any State -> state Equals N.
                Undo.RegisterCompleteObjectUndo(fxController, "Add wardrobe FX state");
                Undo.RegisterCompleteObjectUndo(wardrobeMachine, "Add wardrobe FX state");
                var newState = wardrobeMachine.AddState(stateName);
                newState.motion = clip;
                newState.writeDefaultValues = newWriteDefaults;
                var transition = wardrobeMachine.AddAnyStateTransition(newState);
                transition.hasExitTime = false;
                transition.exitTime = 0f;
                transition.duration = 0f;
                transition.canTransitionToSelf = false;
                transition.AddCondition(AnimatorConditionMode.Equals, newValue, parameterName);
                EditorUtility.SetDirty(fxController);
                EditorUtility.SetDirty(wardrobeMachine);
                EditorUtility.SetDirty(newState);
                controllerReceipt.After = DescribeAsset(fxController);
                controllerReceipt.Status = "pending_verification";

                // d. Add the menu toggle (overflow into a nested SubMenu when needed).
                string appliedMenuPath = "";
                VRCExpressionsMenu appliedMenuTarget = null;
                bool menuToggleAdded = false;
                if (addMenuToggle)
                {
                    var target = ResolveOrCreateMenuTarget(
                        descriptor.expressionsMenu, parameterName, menuToggles, subMenuOverflow, subMenuName, menuAssetDir, menuAssetPath, out appliedMenuPath);
                    if (target != null)
                    {
                        appliedMenuTarget = target;
                        Undo.RegisterCompleteObjectUndo(target, "Add wardrobe menu toggle");
                        if (target.controls == null)
                        {
                            target.controls = new List<VRCExpressionsMenu.Control>();
                        }
                        target.controls.Add(new VRCExpressionsMenu.Control
                        {
                            name = outfitName,
                            type = VRCExpressionsMenu.Control.ControlType.Toggle,
                            parameter = new VRCExpressionsMenu.Control.Parameter { name = parameterName },
                            value = newValue
                        });
                        EditorUtility.SetDirty(target);
                        menuToggleAdded = true;
                        if (menuReceipt != null)
                        {
                            menuReceipt.After = DescribeAsset(descriptor.expressionsMenu);
                            menuReceipt.Status = "pending_verification";
                        }
                    }
                }

                saveScope.Save(fxController, addMenuToggle ? descriptor.expressionsMenu : null, clip);
                sceneSaveScope.Save();
                AssetDatabase.Refresh();
                Undo.CollapseUndoOperations(undoGroup);
                var readbackClip = VerifyClipReadback(createdClipPath, onObjects, offObjects, out var clipEvidence);
                clipReceipt.After = DescribeAsset(readbackClip);
                clipReceipt.Status = "succeeded";
                var existingClipReadback = new List<object>();
                foreach (var item in expectedCurves)
                {
                    var receipt = existingReceipts[item.Key];
                    receipt.After = WardrobeToggleReadback.ReadActiveCurves(item.Key, item.Value);
                    var evidence = SceneObjectCopyCore.ReadStableAssetEvidence(item.Key, "wardrobe binding readback", includeMetaDigest: false);
                    existingClipReadback.Add(new { path = item.Key, fileDigest = evidence.File.Digest });
                    receipt.Status = "succeeded";
                }
                var controllerReadback = ExpressionWritePersistence.SaveAndVerify(
                    controllerBefore, fxController, descriptor, false, false, checkpointAssetPaths);
                var readbackController = AssetDatabase.LoadAssetAtPath<AnimatorController>(fxControllerPath);
                VerifyWardrobeFxReadback(readbackController, wardrobeLayer.name, stateName, parameterName, newValue, newWriteDefaults, readbackClip);
                controllerReceipt.After = DescribeAsset(readbackController);
                controllerReceipt.Status = "succeeded";
                object menuReadback = null;
                if (menuReceipt != null && appliedMenuTarget != null)
                {
                    menuReadback = ExpressionWritePersistence.SaveAndVerify(
                        menuBefore, descriptor.expressionsMenu, descriptor, false, true, checkpointAssetPaths, appliedMenuTarget);
                    VerifyMenuReadback(descriptor.expressionsMenu, outfitName, parameterName, newValue);
                    menuReceipt.After = DescribeAsset(AssetDatabase.LoadAssetAtPath<VRCExpressionsMenu>(rootMenuPath));
                    menuReceipt.Status = "succeeded";
                }
                var sceneReadback = VerifySceneDefaultReadback(
                    sceneReceipts, sceneObjectIds, prefabObjectIds, sceneDefaultActiveByPath,
                    avatarRoot, descriptor.gameObject.scene.path);
                foreach (var receipt in sceneReceipts.Values) receipt.Status = "succeeded";

                var touchedScene = sceneSaveScope.TouchedScene;
                var completedMessage = touchedScene
                    ? $"Added outfit '{outfitName}' as value {newValue} to wardrobe '{parameterName}' on '{descriptor.name}'（{SceneObjectCopyCore.SceneNotSavedNotice}）."
                    : $"Added outfit '{outfitName}' as value {newValue} to wardrobe '{parameterName}' on '{descriptor.name}'.";
                return VRCForgeToolResult.Completed(
                    completedMessage,
                    new
                    {
                        ok = true,
                        preview = false,
                        action = "add_wardrobe_outfit",
                        avatarPath = avatarRootPath,
                        avatarName = descriptor.name,
                        parameterName,
                        outfitName,
                        assignedValue = newValue,
                        fxControllerPath,
                        fxLayerName = wardrobeLayer.name,
                        fxStateName = stateName,
                        clipPath = createdClipPath,
                        writeDefaults = newWriteDefaults,
                        onObjects,
                        objectGlobalObjectIds,
                        offObjects,
                        existingClipChanges,
                        uneditableExistingStates,
                        skippedExistingClips,
                        setObjectsDefaultOff,
                        wardrobeDefaultValue,
                        defaultWardrobeStateNames,
                        sceneDefaultActiveByPath,
                        menuToggleAdded,
                        menuPath = appliedMenuTarget != null ? AssetDatabase.GetAssetPath(appliedMenuTarget) : "",
                        menuPathDisplay = appliedMenuPath,
                        missingSceneBaselinePaths,
                        warnings,
                        transaction = BuildTransaction(receipts, transactionHandle),
                        schema = "vrcforge.wardrobe_outfit_write.receipt.v1",
                        verified = true,
                        saved = !touchedScene,
                        sceneSaved = false,
                        inMemoryReadback = touchedScene,
                        readbackVerified = true,
                        persistedReadback = !touchedScene,
                        persistenceState = touchedScene ? "in_memory" : "persisted",
                        sceneSaveNotice = touchedScene ? SceneObjectCopyCore.SceneNotSavedNotice : string.Empty,
                        committed = true,
                        commitState = "committed",
                        readback = new
                        {
                            clip = new { path = createdClipPath, verified = true, fileDigest = clipEvidence.File.Digest, metaDigest = clipEvidence.Meta.Digest },
                            existingClips = existingClipReadback,
                            controller = controllerReadback, menu = menuReadback, scene = sceneReadback
                        }
                    });
            }
            catch (Exception ex)
            {
                if (mutationStarted)
                {
                    var failed = receipts.FirstOrDefault(item => item.Status == "pending_verification") ?? receipts.FirstOrDefault(item => item.Status == "not_attempted");
                    if (failed != null)
                    {
                        failed.Status = "failed";
                        failed.Error = ex.Message;
                    }
                    return VRCForgeToolResult.FailedWithException($"Add wardrobe outfit failed after mutation: {ex.Message}",
                        ex,
                        new
                    {
                        ok = false,
                        committed = true,
                        commitState = "unknown",
                        checkpointRecoveryRequired = true,
                        avatarPath = recoveryAvatarPath,
                        parameterName = recoveryParameterName,
                        clipPath = recoveryClipPath,
                        transaction = BuildTransaction(receipts, transactionHandle)
                    });
                }
                return VRCForgeToolResult.FailedWithException($"Add wardrobe outfit failed: {ex.Message}\n{ex.StackTrace}", ex);
            }
        }

        private static AnimationClip VerifyClipReadback(string path, IEnumerable<string> onObjects,
            IEnumerable<string> offObjects, out StableAssetEvidence stable)
        {
            AssetDatabase.ImportAsset(path, ImportAssetOptions.ForceSynchronousImport | ImportAssetOptions.ForceUpdate);
            var clip = AssetDatabase.LoadAssetAtPath<AnimationClip>(path);
            if (clip == null) throw new InvalidOperationException("Persisted wardrobe clip is missing: " + path);
            var expected = (onObjects ?? Array.Empty<string>()).Select(item => new { path = item, value = 1f })
                .Concat((offObjects ?? Array.Empty<string>()).Select(item => new { path = item, value = 0f }))
                .ToDictionary(item => item.path, item => item.value, StringComparer.Ordinal);
            var bindings = AnimationUtility.GetCurveBindings(clip);
            if (bindings.Length != expected.Count) throw new InvalidOperationException("Persisted wardrobe clip binding count differs.");
            foreach (var binding in bindings)
            {
                if (binding.type != typeof(GameObject) || binding.propertyName != "m_IsActive" || !expected.TryGetValue(binding.path, out var value))
                    throw new InvalidOperationException("Persisted wardrobe clip has an unexpected binding.");
                var curve = AnimationUtility.GetEditorCurve(clip, binding);
                if (curve == null || curve.length == 0 || curve.keys.Any(key => key.time != 0f || key.value != value))
                    throw new InvalidOperationException("Persisted wardrobe clip curve differs for " + binding.path);
            }
            stable = SceneObjectCopyCore.ReadStableAssetEvidence(path, "wardrobe clip persisted readback");
            var guid = AssetDatabase.AssetPathToGUID(path);
            if (string.IsNullOrWhiteSpace(guid) || stable.Guid != guid) throw new InvalidOperationException("Persisted wardrobe clip GUID differs.");
            return clip;
        }

        private static void VerifyWardrobeFxReadback(AnimatorController controller, string layerName, string stateName,
            string parameterName, int value, bool writeDefaults, AnimationClip clip)
        {
            if (controller == null) throw new InvalidOperationException("Persisted wardrobe FX controller is missing.");
            var layer = controller.layers.SingleOrDefault(item => item.name == layerName);
            if (layer == null) throw new InvalidOperationException("Persisted wardrobe FX layer is missing.");
            var states = FindStatesForReceipt(layer.stateMachine);
            var matches = states.Where(item => item.name == stateName).ToArray();
            if (matches.Length != 1 || matches[0].motion != clip || matches[0].writeDefaultValues != writeDefaults)
                throw new InvalidOperationException("Persisted wardrobe FX state/motion/Write Defaults differs.");
            var transitions = layer.stateMachine.anyStateTransitions.Where(item => item.destinationState == matches[0]).ToArray();
            if (transitions.Length != 1 || transitions[0].hasExitTime || transitions[0].duration != 0f ||
                transitions[0].conditions.Length != 1 || transitions[0].conditions[0].mode != AnimatorConditionMode.Equals ||
                transitions[0].conditions[0].parameter != parameterName || transitions[0].conditions[0].threshold != value)
                throw new InvalidOperationException("Persisted wardrobe FX Equals transition differs.");
            var path = AssetDatabase.GetAssetPath(controller);
            var stable = SceneObjectCopyCore.ReadStableAssetEvidence(path, "wardrobe FX persisted readback");
            if (stable.Guid != AssetDatabase.AssetPathToGUID(path)) throw new InvalidOperationException("Persisted wardrobe FX GUID differs.");
        }

        private static List<AnimatorState> FindStatesForReceipt(AnimatorStateMachine machine)
        {
            var result = new List<AnimatorState>();
            result.AddRange(machine.states.Select(item => item.state));
            foreach (var child in machine.stateMachines) result.AddRange(FindStatesForReceipt(child.stateMachine));
            return result;
        }

        private static void VerifyMenuReadback(VRCExpressionsMenu root, string name, string parameter, int value)
        {
            var found = new List<VRCExpressionsMenu.Control>();
            var seen = new HashSet<VRCExpressionsMenu>();
            Action<VRCExpressionsMenu> visit = null;
            visit = menu =>
            {
                if (menu == null || !seen.Add(menu)) return;
                foreach (var control in menu.controls ?? new List<VRCExpressionsMenu.Control>())
                {
                    if (control.type == VRCExpressionsMenu.Control.ControlType.Toggle && control.name == name &&
                        control.parameter != null && control.parameter.name == parameter && control.value == value) found.Add(control);
                    if (control.subMenu != null) visit(control.subMenu);
                }
            };
            visit(root);
            if (found.Count != 1) throw new InvalidOperationException("Persisted wardrobe menu toggle/value differs.");
        }

        private static Dictionary<string, bool> BuildSceneDefaultActiveStates(
            int defaultValue,
            int newValue,
            IEnumerable<string> newOnObjects)
        {
            var result = new Dictionary<string, bool>(StringComparer.Ordinal);
            foreach (var path in newOnObjects ?? Enumerable.Empty<string>())
                if (!string.IsNullOrWhiteSpace(path)) result[path] = defaultValue == newValue;
            return result;
        }

        private static object VerifySceneDefaultReadback(
            Dictionary<string, TransactionReceipt> receipts,
            Dictionary<string, ulong> objectIds,
            Dictionary<string, PrefabSceneDefaultIdentity> prefabObjectIds,
            Dictionary<string, bool> expectedStates,
            Transform avatarRoot,
            string scenePath)
        {
            if (receipts == null || receipts.Count == 0) return null;
            foreach (var item in receipts)
            {
                var receipt = item.Value;
                var target = ResolveUnderRoot(avatarRoot, item.Key);
                if (target == null || !expectedStates.TryGetValue(item.Key, out var expectedActive)
                    || target.gameObject.activeSelf != expectedActive)
                    throw new InvalidOperationException("Wardrobe scene default state readback differs: " + item.Key);
                receipt.After = new { activeSelf = target.gameObject.activeSelf };
            }
            var normalizedScenePath = (scenePath ?? string.Empty).Replace('\\', '/');
            var scene = avatarRoot != null ? avatarRoot.gameObject.scene : default(UnityEngine.SceneManagement.Scene);
            var sceneGuid = string.IsNullOrEmpty(normalizedScenePath)
                ? (scene.IsValid() ? "untitled:" + scene.handle : string.Empty)
                : AssetDatabase.AssetPathToGUID(normalizedScenePath);
            return new { path = normalizedScenePath, assetGuid = sceneGuid, inMemory = true, sceneSaved = false, defaults = receipts.Keys.ToArray() };
        }

        private static object DescribeAsset(UnityEngine.Object asset)
        {
            return asset == null
                ? (object)new { exists = false }
                : new
                {
                    exists = true,
                    assetPath = AssetDatabase.GetAssetPath(asset),
                    value = JToken.Parse(EditorJsonUtility.ToJson(asset))
                };
        }

        private static object BuildTransaction(List<TransactionReceipt> receipts, string transactionHandle)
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

        private sealed class PrefabSceneDefaultIdentity
        {
            public ulong instanceRootFileId;
            public long sourceFileId;
            public string sourceGuid = "";
        }

        private sealed class TransactionReceipt
        {
            public string Asset = "";
            public object Before;
            public object After;
            public string Status = "not_attempted";
            public string Error = "";
            public bool RolledBack = false;
        }

        // --- FX reconciliation -------------------------------------------------------

        private static AnimatorController GetFxController(VRCAvatarDescriptor descriptor)
        {
            return AvatarAuthoringCrudCore.GetFxController(descriptor);
        }

        private static int FindWardrobeLayerIndex(AnimatorController controller, string parameterName)
        {
            var layers = controller.layers;
            var selected = -1;
            for (var i = 0; i < layers.Length; i++)
            {
                var layer = layers[i];
                if (layer == null || layer.stateMachine == null)
                {
                    continue;
                }
                if (LayerHasEquals(layer.stateMachine, parameterName))
                {
                    if (selected >= 0)
                        throw new InvalidOperationException("Multiple FX layers match the wardrobe parameter; select an unambiguous wardrobe before adding an outfit.");
                    selected = i;
                }
            }
            return selected;
        }

        private static bool LayerHasEquals(AnimatorStateMachine machine, string parameterName)
        {
            if (machine == null)
            {
                return false;
            }
            foreach (var transition in machine.anyStateTransitions ?? Array.Empty<AnimatorStateTransition>())
            {
                if (transition?.conditions == null)
                {
                    continue;
                }
                foreach (var condition in transition.conditions)
                {
                    if (condition.mode == AnimatorConditionMode.Equals
                        && string.Equals(condition.parameter, parameterName, StringComparison.Ordinal))
                    {
                        return true;
                    }
                }
            }
            foreach (var sub in machine.stateMachines)
            {
                if (LayerHasEquals(sub.stateMachine, parameterName))
                {
                    return true;
                }
            }
            return false;
        }

        private static void CollectAnyStateEquals(AnimatorStateMachine machine, string parameterName, List<EqualsInfo> sink)
        {
            if (machine == null)
            {
                return;
            }
            foreach (var transition in machine.anyStateTransitions ?? Array.Empty<AnimatorStateTransition>())
            {
                if (transition?.destinationState == null || transition.conditions == null)
                {
                    continue;
                }
                foreach (var condition in transition.conditions)
                {
                    if (condition.mode == AnimatorConditionMode.Equals
                        && string.Equals(condition.parameter, parameterName, StringComparison.Ordinal))
                    {
                        sink.Add(new EqualsInfo { stateName = transition.destinationState.name ?? "", value = Mathf.RoundToInt(condition.threshold) });
                    }
                }
            }
            foreach (var sub in machine.stateMachines)
            {
                CollectAnyStateEquals(sub.stateMachine, parameterName, sink);
            }
        }

        private static void CollectStatesByName(AnimatorStateMachine machine, Dictionary<string, AnimatorState> sink)
        {
            if (machine == null)
            {
                return;
            }
            foreach (var child in machine.states)
            {
                if (child.state != null)
                {
                    var name = child.state.name ?? "";
                    if (sink.TryGetValue(name, out var existing) && existing != child.state)
                        throw new InvalidOperationException("Wardrobe state name is ambiguous: " + name);
                    sink[name] = child.state;
                }
            }
            foreach (var sub in machine.stateMachines)
            {
                CollectStatesByName(sub.stateMachine, sink);
            }
        }

        private static Dictionary<string, Dictionary<string, bool>> PlanExistingClipChanges(
            IEnumerable<AnimationClip> clips, IReadOnlyDictionary<string, bool> restore, List<object> skippedExistingClips)
        {
            var changes = new Dictionary<string, Dictionary<string, bool>>(StringComparer.Ordinal);
            foreach (var clip in clips)
            {
                var missing = restore.ToDictionary(pair => pair.Key, pair => pair.Value, StringComparer.Ordinal);
                foreach (var binding in AnimationUtility.GetCurveBindings(clip))
                    if (binding.type == typeof(GameObject) && binding.propertyName == "m_IsActive")
                        missing.Remove(binding.path);
                if (missing.Count == 0) continue;
                var path = AssetDatabase.GetAssetPath(clip);
                if (!path.StartsWith("Assets/", StringComparison.Ordinal) || !path.EndsWith(".anim", StringComparison.OrdinalIgnoreCase)
                    || AssetDatabase.LoadAssetAtPath<AnimationClip>(path) != clip)
                {
                    skippedExistingClips.Add(new { clipPath = path, clipName = clip.name,
                        reason = "not_standalone_animation", missingBindings = missing.Keys.ToArray() });
                    continue;
                }
                changes.Add(path, missing);
            }
            return changes;
        }

        private static IEnumerable<string> ReadClipOnObjects(AnimationClip clip)
        {
            if (clip == null)
            {
                yield break;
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
                // Include transient ON keys when deriving the new clip's off-set.
                if (curve.keys.Any(key => key.value >= 0.5f))
                {
                    yield return binding.path;
                }
            }
        }

        // --- Menu reconciliation / placement -----------------------------------------

        private static void CollectMenuToggles(
            VRCExpressionsMenu menu,
            VRCExpressionsMenu parent,
            string parentPath,
            string parameterName,
            List<MenuToggleRef> sink,
            HashSet<int> visited,
            int depth)
        {
            if (menu == null || depth > 8 || menu.controls == null)
            {
                return;
            }
            if (!visited.Add(menu.GetInstanceID()))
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
                var path = string.IsNullOrWhiteSpace(parentPath) ? name : $"{parentPath}/{name}";
                if (control.parameter != null && string.Equals(control.parameter.name, parameterName, StringComparison.Ordinal))
                {
                    sink.Add(new MenuToggleRef { menu = menu, value = Mathf.RoundToInt(control.value), menuPath = path, depth = depth });
                }
                if (control.type == VRCExpressionsMenu.Control.ControlType.SubMenu && control.subMenu != null)
                {
                    CollectMenuToggles(control.subMenu, menu, path, parameterName, sink, visited, depth + 1);
                }
            }
        }

        private static MenuPlan PlanMenuPlacement(
            VRCExpressionsMenu rootMenu,
            string parameterName,
            List<MenuToggleRef> menuToggles,
            bool subMenuOverflow,
            string subMenuName)
        {
            if (rootMenu == null)
            {
                return new MenuPlan { menu = null, menuPathDisplay = "", createsSubMenu = false };
            }
            var existingWithRoom = FindBestMenuRef(menuToggles, true);
            if (existingWithRoom != null)
            {
                return new MenuPlan { menu = existingWithRoom.menu, menuPathDisplay = "(existing wardrobe menu)", createsSubMenu = false };
            }
            var existingHome = FindBestMenuRef(menuToggles, false);
            if (existingHome != null)
            {
                return subMenuOverflow
                    ? new MenuPlan { menu = existingHome.menu, menuPathDisplay = subMenuName + " (nested SubMenu)", createsSubMenu = true }
                    : new MenuPlan { menu = null, menuPathDisplay = "", createsSubMenu = false };
            }
            if ((rootMenu.controls?.Count ?? 0) < VRCExpressionsMenu.MAX_CONTROLS)
            {
                return new MenuPlan { menu = rootMenu, menuPathDisplay = "(root menu)", createsSubMenu = false };
            }
            if (subMenuOverflow)
            {
                return new MenuPlan { menu = rootMenu, menuPathDisplay = subMenuName + " (new SubMenu)", createsSubMenu = true };
            }
            return new MenuPlan { menu = null, menuPathDisplay = "", createsSubMenu = false };
        }

        private static VRCExpressionsMenu ResolveOrCreateMenuTarget(
            VRCExpressionsMenu rootMenu,
            string parameterName,
            List<MenuToggleRef> menuToggles,
            bool subMenuOverflow,
            string subMenuName,
            string assetDir,
            string plannedSubMenuPath,
            out string appliedMenuPath)
        {
            appliedMenuPath = "";
            if (rootMenu == null)
            {
                return null;
            }
            var existingWithRoom = FindBestMenuRef(menuToggles, true);
            if (existingWithRoom != null)
            {
                appliedMenuPath = "(existing wardrobe menu)";
                return existingWithRoom.menu;
            }
            var existingHome = FindBestMenuRef(menuToggles, false);
            if (existingHome != null)
            {
                if (!subMenuOverflow)
                {
                    return null;
                }
                return CreateOverflowSubMenu(existingHome.menu, parameterName, subMenuName, assetDir, plannedSubMenuPath, true, out appliedMenuPath);
            }
            if ((rootMenu.controls?.Count ?? 0) < VRCExpressionsMenu.MAX_CONTROLS)
            {
                appliedMenuPath = "(root menu)";
                return rootMenu;
            }
            if (!subMenuOverflow)
            {
                return null;
            }

            return CreateOverflowSubMenu(rootMenu, parameterName, subMenuName, assetDir, plannedSubMenuPath, true, out appliedMenuPath);
        }

        private static MenuToggleRef FindBestMenuRef(List<MenuToggleRef> menuToggles, bool requireCapacity)
        {
            MenuToggleRef best = null;
            foreach (var toggle in menuToggles)
            {
                if (toggle?.menu == null)
                {
                    continue;
                }
                if (requireCapacity && (toggle.menu.controls?.Count ?? 0) >= VRCExpressionsMenu.MAX_CONTROLS)
                {
                    continue;
                }
                if (best == null || toggle.depth >= best.depth)
                {
                    best = toggle;
                }
            }
            return best;
        }

        private static VRCExpressionsMenu CreateOverflowSubMenu(
            VRCExpressionsMenu owner,
            string parameterName,
            string subMenuName,
            string assetDir,
            string plannedSubMenuPath,
            bool splitFullOwner,
            out string appliedMenuPath)
        {
            appliedMenuPath = "";
            if (owner == null)
            {
                return null;
            }

            AvatarAuthoringCrudCore.EnsureAssetFolder(assetDir);
            var subMenu = ScriptableObject.CreateInstance<VRCExpressionsMenu>();
            subMenu.controls = new List<VRCExpressionsMenu.Control>();
            var subPath = GeneratedAssetPaths.ValidateNewAssetPath(plannedSubMenuPath);
            AssetDatabase.CreateAsset(subMenu, subPath);

            Undo.RegisterCompleteObjectUndo(owner, "Add wardrobe submenu");
            if (owner.controls == null)
            {
                owner.controls = new List<VRCExpressionsMenu.Control>();
            }
            if (splitFullOwner)
            {
                while (owner.controls.Count >= VRCExpressionsMenu.MAX_CONTROLS && owner.controls.Count > 0)
                {
                    var moveIndex = FindLastControlIndex(owner.controls, parameterName);
                    var moved = owner.controls[moveIndex];
                    owner.controls.RemoveAt(moveIndex);
                    subMenu.controls.Insert(0, moved);
                }
            }
            owner.controls.Add(new VRCExpressionsMenu.Control
            {
                name = subMenuName,
                type = VRCExpressionsMenu.Control.ControlType.SubMenu,
                subMenu = subMenu
            });
            EditorUtility.SetDirty(owner);
            EditorUtility.SetDirty(subMenu);
            appliedMenuPath = subMenuName;
            return subMenu;
        }

        private static int FindLastControlIndex(List<VRCExpressionsMenu.Control> controls, string parameterName)
        {
            for (var i = controls.Count - 1; i >= 0; i--)
            {
                var control = controls[i];
                if (control?.parameter != null && string.Equals(control.parameter.name, parameterName, StringComparison.Ordinal))
                {
                    return i;
                }
            }
            return controls.Count - 1;
        }

        // --- Path / naming helpers ---------------------------------------------------

        private static Transform ResolveUnderRoot(Transform root, string rawPath)
        {
            var path = NormalizePath(rawPath);
            if (string.IsNullOrEmpty(path)) return null;
            if (path.Equals(root.name, StringComparison.Ordinal))
            {
                if (root.GetComponentsInChildren<Transform>(true).Any(item => item != root && item.name == path))
                    throw new InvalidOperationException("Wardrobe object path is ambiguous: " + rawPath);
                return root;
            }
            var qualified = path.Contains("/");
            var prefixed = path.StartsWith(root.name + "/", StringComparison.Ordinal)
                ? path.Substring(root.name.Length + 1) : null;
            var descendants = root.GetComponentsInChildren<Transform>(true)
                .Where(item => item != root).ToArray();
            var matches = descendants.Where(item => qualified
                ? RelativePath(root, item).Equals(path, StringComparison.Ordinal)
                    || (prefixed != null && RelativePath(root, item).Equals(prefixed, StringComparison.Ordinal))
                : item.name.Equals(path, StringComparison.Ordinal)).ToArray();
            if (matches.Length > 1)
                throw new InvalidOperationException("Wardrobe object path is ambiguous: " + rawPath);
            return matches.SingleOrDefault();
        }

        private static string RelativePath(Transform root, Transform target)
        {
            var segments = new Stack<string>();
            var current = target;
            while (current != null && current != root)
            {
                segments.Push(current.name);
                current = current.parent;
            }
            return string.Join("/", segments);
        }

        private static string MakeUniqueStateName(Dictionary<string, AnimatorState> existing, string baseName)
        {
            if (!existing.ContainsKey(baseName))
            {
                return baseName;
            }
            for (var i = 2; i < 1000; i++)
            {
                var candidate = baseName + "_" + i;
                if (!existing.ContainsKey(candidate))
                {
                    return candidate;
                }
            }
            return baseName + "_" + Guid.NewGuid().ToString("N").Substring(0, 6);
        }

        private static List<string> ReadStringArray(JObject @params, params string[] keys)
        {
            var result = new List<string>();
            foreach (var key in keys)
            {
                if (@params[key] is JArray array)
                {
                    foreach (var item in array)
                    {
                        var value = (item?.ToString() ?? string.Empty).Trim();
                        if (!string.IsNullOrWhiteSpace(value) && !result.Contains(value))
                        {
                            result.Add(value);
                        }
                    }
                }
                else if (@params[key] != null && @params[key].Type == JTokenType.String)
                {
                    var value = @params[key].ToString().Trim();
                    if (!string.IsNullOrWhiteSpace(value) && !result.Contains(value))
                    {
                        result.Add(value);
                    }
                }
            }
            return result;
        }

        private static string Sanitize(string value, string fallback)
        {
            var cleaned = new string((value ?? string.Empty).Select(c => char.IsLetterOrDigit(c) || c == '_' ? c : '_').ToArray()).Trim('_');
            return string.IsNullOrWhiteSpace(cleaned) ? fallback : cleaned;
        }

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

        private class EqualsInfo
        {
            public string stateName;
            public int value;
        }

        private class MenuToggleRef
        {
            public VRCExpressionsMenu menu;
            public int value;
            public string menuPath;
            public int depth;
        }

        private class MenuPlan
        {
            public VRCExpressionsMenu menu;
            public string menuPathDisplay;
            public bool createsSubMenu;
        }
    }
}
