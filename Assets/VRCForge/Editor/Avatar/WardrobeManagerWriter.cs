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
    internal sealed class WardrobeAssetSaveScope
    {
        private readonly HashSet<string> paths;

        internal WardrobeAssetSaveScope(params UnityEngine.Object[] roots)
        {
            paths = Collect(roots);
            foreach (var path in paths)
                if (AssetDatabase.LoadAllAssetsAtPath(path).Any(asset => asset != null && EditorUtility.IsDirty(asset)))
                    throw new InvalidOperationException("Save the affected wardrobe asset before editing: " + path);
        }

        internal void Save(params UnityEngine.Object[] roots)
        {
            paths.UnionWith(Collect(roots));
            foreach (var path in paths.OrderBy(value => value, StringComparer.Ordinal))
            {
                if (AssetDatabase.LoadMainAssetAtPath(path) == null) continue;
                AssetDatabase.SaveAssetIfDirty(new GUID(AssetDatabase.AssetPathToGUID(path)));
            }
        }

        private static HashSet<string> Collect(IEnumerable<UnityEngine.Object> roots)
        {
            var result = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            var pending = new Stack<UnityEngine.Object>(roots.Where(asset => asset != null));
            var visited = new HashSet<int>();
            while (pending.Count > 0)
            {
                var asset = pending.Pop();
                if (!visited.Add(asset.GetInstanceID())) continue;
                var path = AssetDatabase.GetAssetPath(asset);
                if (string.IsNullOrWhiteSpace(path))
                    throw new InvalidOperationException("Wardrobe asset has no persistent path.");
                result.Add(path);
                if (asset is VRCExpressionsMenu menu)
                    foreach (var control in menu.controls ?? new List<VRCExpressionsMenu.Control>())
                        if (control?.subMenu != null) pending.Push(control.subMenu);
            }
            return result;
        }
    }

    // High-risk wardrobe management writer for existing int-exclusive wardrobes.
    // Complements WardrobeScanner and WardrobeOutfitWriter:
    //   - remove_outfit: remove menu toggles + FX Any-State Equals binding/state;
    //     deactivate the outfit objects by default, delete only if requested.
    //   - rename_outfit: rename matching menu toggle(s) and FX state(s).
    //   - reorder_outfits: reorder wardrobe menu toggles by int value, preserving
    //     existing control objects and overflowing into nested SubMenus.
    //   - set_default: set the expression Int parameter default value.
    //   - delete_wardrobe: remove the expression parameter, menu toggles, and FX
    //     wardrobe bindings/layers; scene objects are preserved unless requested.
    // All writes support preview and Undo. Asset deletion is opt-in.
    [VRCForgeCommand(
        toolId: "vrc_manage_wardrobe",
        PreviewMode = VRCForgePreviewMode.Explicit,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = AvatarCommandDescriptions.ManageWardrobe
    )]
    public static class WardrobeManagerWriter
    {
        public class Parameters
        {
            [VRCForgeInput("Operation: remove_outfit, rename_outfit, reorder_outfits, set_default, or delete_wardrobe.", IsRequired = true)]
            public string action { get; set; } = "";
            [VRCForgeInput("Avatar root path; empty is allowed only when the descriptor selection is unambiguous.", IsRequired = false)]
            public string avatarPath { get; set; } = "";
            [VRCForgeInput("Existing Int wardrobe parameter name.", IsRequired = true)]
            public string parameterName { get; set; } = "";
            [VRCForgeInput("Target outfit/control/state name for single-outfit actions.", IsRequired = false)]
            public string targetName { get; set; } = "";
            [VRCForgeInput("Target Int value for single-outfit actions.", IsRequired = false)]
            public int? targetValue { get; set; }
            [VRCForgeInput("New outfit name, required for rename_outfit.", IsRequired = false)]
            public string newName { get; set; } = "";
            [VRCForgeInput("Ordered wardrobe Int values, required for reorder_outfits.", IsRequired = false)]
            public int[] orderValues { get; set; } = new int[0];
            [VRCForgeInput("Report the action plan without modifying assets or the scene.", IsRequired = false)]
            public bool? preview { get; set; } = false;
            [VRCForgeInput("Delete selected scene objects when removing an outfit.", IsRequired = false)]
            public bool? deleteObjects { get; set; } = false;
            [VRCForgeInput("Deactivate selected scene objects when removing an outfit.", IsRequired = false)]
            public bool? deactivateObjects { get; set; }
            [VRCForgeInput("Delete generated clip assets where safe.", IsRequired = false)]
            public bool? deleteGeneratedAssets { get; set; } = false;
            [VRCForgeInput("Assets-relative output root for newly generated wardrobe menus; defaults to the avatar's generated Wardrobe directory.", IsRequired = false)]
            public string assetDir { get; set; } = "";
        }

        public static object HandleCommand(JObject @params)
        {
            try
            {
                @params = @params ?? new JObject();
                var action = NormalizeAction(@params["action"]?.ToString() ?? "");
                var preview = @params["preview"]?.Value<bool?>() ?? false;
                var avatarPath = (@params["avatarPath"]?.ToString() ?? "").Trim();
                var parameterName = (@params["parameterName"]?.ToString() ?? "").Trim();
                var targetName = FirstNonEmpty(
                    @params["outfitName"]?.ToString(),
                    @params["targetName"]?.ToString(),
                    @params["stateName"]?.ToString(),
                    @params["controlName"]?.ToString());
                var newName = FirstNonEmpty(@params["newName"]?.ToString(), @params["newOutfitName"]?.ToString());
                var deleteObjects = @params["deleteObjects"]?.Value<bool?>() ?? false;
                var deactivateObjects = @params["deactivateObjects"]?.Value<bool?>() ?? action == "remove_outfit";
                var deleteGeneratedAssets = @params["deleteGeneratedAssets"]?.Value<bool?>() ?? false;

                if (string.IsNullOrWhiteSpace(action))
                {
                    return VRCForgeToolResult.Failed("action is required: remove_outfit, rename_outfit, reorder_outfits, set_default, or delete_wardrobe.");
                }
                if (string.IsNullOrWhiteSpace(parameterName))
                {
                    return VRCForgeToolResult.Failed("parameterName is required.");
                }
                if (action == "rename_outfit" && string.IsNullOrWhiteSpace(newName))
                {
                    return VRCForgeToolResult.Failed("newName is required for rename_outfit.");
                }
                var descriptor = ResolveAvatarDescriptor(avatarPath);
                var assetDir = GeneratedAssetPaths.ResolveDirectory(@params["assetDir"]?.ToString() ?? @params["clipOutputDir"]?.ToString(),
                    descriptor.name, GeneratedAssetPaths.Menus, "Wardrobe", categorizeExplicit: true);
                var context = BuildContext(descriptor, parameterName);

                List<int> targetValues;
                if (action == "delete_wardrobe")
                {
                    targetValues = context.AllValues().ToList();
                }
                else if (action == "reorder_outfits")
                {
                    targetValues = ReadIntArray(@params, "orderValues", "order_values");
                    if (targetValues.Count == 0)
                    {
                        return VRCForgeToolResult.Failed("orderValues is required for reorder_outfits.");
                    }
                }
                else if (action == "set_default")
                {
                    targetValues = ResolveRequiredTargetValues(@params, context, targetName, allowMany: false);
                }
                else
                {
                    targetValues = ResolveRequiredTargetValues(@params, context, targetName, allowMany: false);
                }

                var plan = BuildPlan(action, descriptor, context, targetValues, newName, deleteObjects, deactivateObjects, deleteGeneratedAssets);
                plan.menuAssetDir = assetDir;
                plan.newMenuAssetPaths = action == "reorder_outfits"
                    ? PlanReorderMenuPaths(context, targetValues, assetDir) : new List<string>();
                if (preview)
                {
                    return VRCForgeToolResult.Completed($"Preview: would {action} for wardrobe '{parameterName}'.", new
                    {
                        ok = true,
                        preview = true,
                        plan
                    });
                }

                if (action == "rename_outfit")
                {
                    var evidence = RenameOutfitVerified(context, targetValues, newName);
                    return VRCForgeToolResult.Completed($"Wardrobe action '{action}' saved and verified for '{parameterName}'.", new
                    {
                        ok = true, preview = false, action,
                        avatarPath = GetTransformPath(descriptor.transform), avatarName = descriptor.name,
                        parameterName, targetValues, newName, deleteObjects, deactivateObjects, deleteGeneratedAssets,
                        affectedMenuControls = plan.affectedMenuControls, affectedFxStates = plan.affectedFxStates,
                        affectedObjects = plan.affectedObjects, warnings = plan.warnings,
                        mutationStarted = true, committed = true, commitState = "committed",
                        persistenceState = "verified", verified = true,
                        verification = new { state = "verified", before = evidence["before"], after = evidence["after"] }
                    });
                }

                var saveRoots = action == "set_default"
                    ? new UnityEngine.Object[] { context.parametersAsset }
                    : action == "reorder_outfits"
                        ? new UnityEngine.Object[] { context.rootMenu }
                        : new UnityEngine.Object[] { context.rootMenu, context.fxController,
                            action == "delete_wardrobe" ? context.parametersAsset : null };
                var saveScope = new WardrobeAssetSaveScope(saveRoots);
                var changesScene = ((action == "remove_outfit" && (deleteObjects || deactivateObjects))
                    || (action == "delete_wardrobe" && deleteObjects))
                    && plan.affectedObjects.Select(path => ResolveUnderRoot(descriptor.transform, path))
                        .Any(item => item != null && item != descriptor.transform
                            && (deleteObjects || item.gameObject.activeSelf));
                var sceneSaveScope = new WardrobeSceneSaveScope(changesScene ? descriptor.gameObject : null);
                Undo.IncrementCurrentGroup();
                var undoGroup = Undo.GetCurrentGroup();
                Undo.SetCurrentGroupName($"VRCForge: Manage Wardrobe '{parameterName}'");
                ApplyAction(action, descriptor, context, targetValues, newName, deleteObjects, deactivateObjects, deleteGeneratedAssets, assetDir, new Queue<string>(plan.newMenuAssetPaths), @params);
                saveScope.Save(saveRoots);
                sceneSaveScope.Save();
                AssetDatabase.Refresh();
                Undo.CollapseUndoOperations(undoGroup);

                var completedMessage = changesScene
                    ? $"Wardrobe action '{action}' completed for '{parameterName}'（{SceneObjectCopyCore.SceneNotSavedNotice}）."
                    : $"Wardrobe action '{action}' completed for '{parameterName}'.";
                return VRCForgeToolResult.Completed(completedMessage, new
                {
                    ok = true,
                    preview = false,
                    action,
                    avatarPath = GetTransformPath(descriptor.transform),
                    avatarName = descriptor.name,
                    parameterName,
                    targetValues,
                    newName,
                    deleteObjects,
                    deactivateObjects,
                    deleteGeneratedAssets,
                    saved = !changesScene,
                    sceneSaved = false,
                    inMemoryReadback = changesScene,
                    readbackVerified = true,
                    persistedReadback = !changesScene,
                    persistenceState = changesScene ? "in_memory" : "persisted",
                    sceneSaveNotice = changesScene ? SceneObjectCopyCore.SceneNotSavedNotice : string.Empty,
                    affectedMenuControls = plan.affectedMenuControls,
                    affectedFxStates = plan.affectedFxStates,
                    affectedObjects = plan.affectedObjects,
                    warnings = plan.warnings
                });
            }
            catch (Exception ex)
            {
                return VRCForgeToolResult.FailedWithException($"Manage wardrobe failed: {ex.Message}\n{ex.StackTrace}", ex);
            }
        }

        private static void ApplyAction(
            string action,
            VRCAvatarDescriptor descriptor,
            WardrobeContext context,
            List<int> targetValues,
            string newName,
            bool deleteObjects,
            bool deactivateObjects,
            bool deleteGeneratedAssets,
            string assetDir,
            Queue<string> plannedMenuPaths,
            JObject @params)
        {
            switch (action)
            {
                case "remove_outfit":
                    RemoveOutfit(descriptor, context, targetValues, deleteObjects, deactivateObjects, deleteGeneratedAssets);
                    break;
                case "rename_outfit":
                    RenameOutfit(context, targetValues, newName);
                    break;
                case "reorder_outfits":
                    ReorderOutfits(context, targetValues, assetDir, plannedMenuPaths);
                    break;
                case "set_default":
                    SetDefaultValue(context, targetValues[0]);
                    break;
                case "delete_wardrobe":
                    DeleteWardrobe(descriptor, context, deleteObjects, deleteGeneratedAssets);
                    break;
                default:
                    throw new InvalidOperationException($"Unsupported wardrobe action: {action}");
            }
        }

        private static WardrobeManagePlan BuildPlan(
            string action,
            VRCAvatarDescriptor descriptor,
            WardrobeContext context,
            List<int> targetValues,
            string newName,
            bool deleteObjects,
            bool deactivateObjects,
            bool deleteGeneratedAssets)
        {
            var targetSet = new HashSet<int>(targetValues);
            var menuTargets = action == "delete_wardrobe"
                ? context.menuControls
                : context.menuControls.Where(item => targetSet.Contains(item.value)).ToList();
            var transitionTargets = action == "delete_wardrobe"
                ? context.transitions
                : context.transitions.Where(item => targetSet.Contains(item.value)).ToList();
            var stateTargets = transitionTargets
                .Select(item => item.state)
                .Where(item => item != null)
                .Distinct()
                .Select(item => item.name ?? "")
                .Where(item => !string.IsNullOrWhiteSpace(item))
                .OrderBy(item => item, StringComparer.Ordinal)
                .ToList();
            var objectTargets = CollectOnObjects(transitionTargets);
            var warnings = new List<string>();

            if ((action == "remove_outfit" && (deleteObjects || deactivateObjects))
                || (action == "delete_wardrobe" && deleteObjects))
                foreach (var objectPath in objectTargets)
                    if (ResolveUnderRoot(descriptor.transform, objectPath) == null)
                        throw new InvalidOperationException("Wardrobe object path was not found: " + objectPath);

            if (action == "remove_outfit" && objectTargets.Count == 0)
            {
                warnings.Add("No m_IsActive on-objects were found in the target outfit clip(s); only menu/FX bindings will be removed.");
            }
            if (action == "delete_wardrobe" && !deleteObjects)
            {
                warnings.Add("Scene outfit objects will be preserved because deleteObjects is false.");
            }
            if (deleteGeneratedAssets)
            {
                warnings.Add("Generated animation clip assets referenced by removed states may be deleted.");
            }

            return new WardrobeManagePlan
            {
                action = action,
                avatarPath = GetTransformPath(descriptor.transform),
                avatarName = descriptor.name,
                parameterName = context.parameterName,
                targetValues = targetValues,
                newName = newName,
                deleteObjects = deleteObjects,
                deactivateObjects = deactivateObjects,
                deleteGeneratedAssets = deleteGeneratedAssets,
                affectedMenuControls = menuTargets.Select(item => new MenuControlPlan { menuPath = item.menuPath, value = item.value, name = item.control.name ?? "" }).ToList(),
                affectedFxStates = stateTargets,
                affectedObjects = objectTargets,
                affectedFxLayers = context.layersWithWardrobeEquals.Select(item => item.name).ToList(),
                warnings = warnings
            };
        }

        private static void RemoveOutfit(
            VRCAvatarDescriptor descriptor,
            WardrobeContext context,
            List<int> targetValues,
            bool deleteObjects,
            bool deactivateObjects,
            bool deleteGeneratedAssets)
        {
            var targetSet = new HashSet<int>(targetValues);
            var transitions = context.transitions.Where(item => targetSet.Contains(item.value)).ToList();
            var targetStates = transitions.Select(item => item.state).Where(item => item != null).Distinct().ToList();
            var objectPaths = CollectOnObjects(transitions);

            RemoveMenuControls(context, item => targetSet.Contains(item.value));
            RemoveTransitions(context, transitions);
            RemoveUnsharedStates(context, targetStates);
            HandleObjects(descriptor, objectPaths, deleteObjects, deactivateObjects);
            DeleteStateClipAssets(context, targetStates, deleteGeneratedAssets);
        }

        private static JObject RenameOutfitVerified(WardrobeContext context, List<int> targetValues, string newName)
        {
            var selected = new HashSet<int>(targetValues);
            var rows = new JArray();
            foreach (var item in context.menuControls.Where(item => selected.Contains(item.value)))
            {
                var row = RenameAssetIdentity(item.menu);
                row["kind"] = "menu"; row["index"] = item.index;
                row["controlCount"] = item.menu.controls.Count;
                row["control"] = RenameControlEvidence(item.control);
                rows.Add(row);
            }
            foreach (var state in context.transitions.Where(item => selected.Contains(item.value))
                .Select(item => item.state).Where(item => item != null).Distinct())
            {
                var row = RenameAssetIdentity(state);
                row["kind"] = "state"; row["name"] = state.name;
                rows.Add(row);
            }
            if (rows.Count == 0) throw new InvalidOperationException("Rename has no persisted targets.");
            var expected = (JArray)rows.DeepClone();
            foreach (JObject row in expected)
            {
                if (row["kind"].ToString() == "menu") row["control"]["name"] = newName;
                else row["name"] = Sanitize(newName, "Outfit");
            }
            Undo.IncrementCurrentGroup();
            var group = Undo.GetCurrentGroup();
            RenameOutfit(context, targetValues, newName);
            Undo.FlushUndoRecordObjects();
            foreach (var path in rows.Select(row => row["path"].ToString()).Distinct())
            {
                AssetDatabase.SaveAssetIfDirty(new GUID(AssetDatabase.AssetPathToGUID(path)));
                AssetDatabase.ImportAsset(path, ImportAssetOptions.ForceSynchronousImport | ImportAssetOptions.ForceUpdate);
            }
            var after = new JArray();
            foreach (JObject row in rows)
            {
                var path = row["path"].ToString();
                var matches = AssetDatabase.LoadAllAssetsAtPath(path).Where(asset => asset != null
                    && AssetDatabase.TryGetGUIDAndLocalFileIdentifier(asset, out string guid, out long id)
                    && guid == row["guid"].ToString() && id == row["localId"].Value<long>()).ToList();
                if (matches.Count != 1 || EditorUtility.IsDirty(matches[0]))
                    throw new InvalidOperationException("Saved rename target missing, ambiguous or dirty.");
                var actual = (JObject)row.DeepClone();
                if (row["kind"].ToString() == "menu")
                {
                    var menu = matches[0] as VRCExpressionsMenu;
                    var index = row["index"].Value<int>();
                    if (menu == null || menu.controls == null || index < 0 || index >= menu.controls.Count)
                        throw new InvalidOperationException("Saved rename menu control is missing.");
                    actual["controlCount"] = menu.controls.Count;
                    actual["control"] = RenameControlEvidence(menu.controls[index]);
                }
                else
                {
                    if (!(matches[0] is AnimatorState)) throw new InvalidOperationException("Saved rename state type changed.");
                    actual["name"] = matches[0].name;
                }
                after.Add(actual);
            }
            AssertRenameReadback(expected, after);
            Undo.CollapseUndoOperations(group);
            return new JObject { ["before"] = rows, ["after"] = after };
        }

        private static JObject RenameControlEvidence(VRCExpressionsMenu.Control control)
        {
            return new JObject { ["name"] = control.name, ["type"] = control.type.ToString(),
                ["parameter"] = control.parameter?.name, ["value"] = control.value };
        }

        private static JObject RenameAssetIdentity(UnityEngine.Object asset)
        {
            var path = AssetDatabase.GetAssetPath(asset);
            if (string.IsNullOrEmpty(path) || !AssetDatabase.TryGetGUIDAndLocalFileIdentifier(asset, out string guid, out long id))
                throw new InvalidOperationException("Rename requires saved asset identities.");
            return new JObject { ["path"] = path, ["guid"] = guid, ["localId"] = id };
        }

        private static void AssertRenameReadback(JArray expected, JArray actual)
        {
            if (expected.Count == 0 || expected.Count != actual.Count || !JToken.DeepEquals(expected, actual))
                throw new InvalidOperationException("Saved wardrobe rename differs from the complete approved targets.");
        }

        private static void RenameOutfit(WardrobeContext context, List<int> targetValues, string newName)
        {
            var targetSet = new HashSet<int>(targetValues);
            foreach (var item in context.menuControls.Where(item => targetSet.Contains(item.value)))
            {
                Undo.RegisterCompleteObjectUndo(item.menu, "Rename wardrobe menu control");
                item.control.name = newName;
                EditorUtility.SetDirty(item.menu);
            }

            var states = context.transitions
                .Where(item => targetSet.Contains(item.value))
                .Select(item => item.state)
                .Where(item => item != null)
                .Distinct()
                .ToList();
            foreach (var state in states)
            {
                Undo.RegisterCompleteObjectUndo(state, "Rename wardrobe FX state");
                state.name = Sanitize(newName, "Outfit");
                EditorUtility.SetDirty(state);
            }
        }

        private static List<string> PlanReorderMenuPaths(WardrobeContext context, List<int> orderValues, string assetDir)
        {
            var target = context.menuControls.OrderBy(item => item.depth).Select(item => item.menu)
                .FirstOrDefault(item => item != null) ?? context.rootMenu;
            if (target == null) throw new InvalidOperationException("Avatar has no expressions menu to reorder.");
            var initialCount = target.controls?.Count ?? 0;
            var remainingCount = initialCount - context.menuControls.Where(item => item.menu == target)
                .Select(item => item.index).Where(index => index >= 0 && index < initialCount).Distinct().Count();
            var itemCount = orderValues.Sum(value => context.menuControls.Count(item => item.value == value))
                + context.menuControls.Count(item => !orderValues.Contains(item.value));
            var paths = new List<string>();
            for (var index = 0; index < itemCount; index++)
            {
                if (remainingCount >= VRCExpressionsMenu.MAX_CONTROLS)
                {
                    var suffix = paths.Count == 0 ? "" : "_" + (paths.Count + 1);
                    paths.Add(GeneratedAssetPaths.UniqueAssetPath($"{assetDir}/{Sanitize(context.parameterName, "Wardrobe")}_Reordered{suffix}_SubMenu.asset"));
                    remainingCount -= VRCExpressionsMenu.MAX_CONTROLS - 1;
                }
                remainingCount++;
            }
            return paths;
        }

        private static void ReorderOutfits(WardrobeContext context, List<int> orderValues, string assetDir, Queue<string> plannedMenuPaths)
        {
            var existingByValue = context.menuControls
                .GroupBy(item => item.value)
                .ToDictionary(group => group.Key, group => group.ToList());
            foreach (var value in orderValues)
            {
                if (!existingByValue.ContainsKey(value))
                {
                    throw new InvalidOperationException($"Cannot reorder wardrobe: value {value} has no menu toggle for '{context.parameterName}'.");
                }
            }

            var ordered = new List<MenuControlRef>();
            foreach (var value in orderValues)
            {
                ordered.AddRange(existingByValue[value].OrderBy(item => item.menuPath, StringComparer.Ordinal));
            }
            ordered.AddRange(context.menuControls
                .Where(item => !orderValues.Contains(item.value))
                .OrderBy(item => item.menuPath, StringComparer.Ordinal));

            var targetMenu = context.menuControls
                .OrderBy(item => item.depth)
                .Select(item => item.menu)
                .FirstOrDefault(item => item != null)
                ?? context.rootMenu;
            if (targetMenu == null)
            {
                throw new InvalidOperationException("Avatar has no expressions menu to reorder.");
            }

            foreach (var group in context.menuControls.GroupBy(item => item.menu))
            {
                var menu = group.Key;
                if (menu?.controls == null)
                {
                    continue;
                }
                Undo.RegisterCompleteObjectUndo(menu, "Reorder wardrobe menu controls");
                foreach (var item in group.OrderByDescending(item => item.index))
                {
                    if (item.index >= 0 && item.index < menu.controls.Count)
                    {
                        menu.controls.RemoveAt(item.index);
                    }
                }
                EditorUtility.SetDirty(menu);
            }

            var current = targetMenu;
            foreach (var item in ordered)
            {
                current = EnsureMenuHasRoom(current, assetDir, plannedMenuPaths);
                Undo.RegisterCompleteObjectUndo(current, "Reorder wardrobe menu controls");
                if (current.controls == null)
                {
                    current.controls = new List<VRCExpressionsMenu.Control>();
                }
                current.controls.Add(item.control);
                EditorUtility.SetDirty(current);
            }
        }

        internal static void PlanOption(UnityEditPlan plan, JObject args)
        {
            UnityEditPlan.Fields(args, "target", "parameter", "value", "name", "makeDefault", "clip");
            var avatar = plan.Target<GameObject>(args["target"])();
            var descriptor = avatar.GetComponent<VRCAvatarDescriptor>();
            UnityEditPlan.Need(descriptor, "Expected an existing Avatar descriptor.");
            var parameter = UnityEditPlan.Text(args, "parameter");
            int value = (int)args["value"];
            var toggle = descriptor.expressionParameters?.parameters?.SingleOrDefault(p => p.name == parameter
                && p.valueType == VRCExpressionParameters.ValueType.Bool);
            if (toggle != null)
            {
                var entries = new List<MenuControlRef>();
                CollectMenuControls(descriptor.expressionsMenu, "", parameter, entries, new HashSet<int>(), 0);
                var entry = entries.Single(c => c.value == value);
                UnityEditPlan.Need(args["clip"] == null && (value == 0 || value == 1), "Edit toggle clips with curve steps.");
                bool changeDefault = (bool?)args["makeDefault"] == true;
                string title = args["name"] == null ? null : UnityEditPlan.Text(args, "name");
                UnityEditPlan.Need(changeDefault || title != null, "No toggle change.");
                plan.Before("menu", entry.control.name);
                plan.Before("default", toggle.defaultValue);
                if (title != null) plan.EditAsset(entry.menu);
                if (changeDefault) plan.EditAsset(descriptor.expressionParameters);
                plan.Apply(() =>
                {
                    if (title != null)
                    {
                        Undo.RegisterCompleteObjectUndo(entry.menu, UnityEditPlan.Label);
                        entry.control.name = title;
                    }
                    if (changeDefault)
                    {
                        Undo.RegisterCompleteObjectUndo(descriptor.expressionParameters, UnityEditPlan.Label);
                        toggle.defaultValue = value;
                    }
                });
                plan.Verify(() => UnityEditPlan.Need((title == null || entry.control.name == title) &&
                    (!changeDefault || toggle.defaultValue == value), "Toggle readback failed."));
                return;
            }
            var context = BuildContext(descriptor, parameter);
            var controls = context.menuControls.Where(c => c.value == value).ToList();
            var states = context.transitions.Where(t => t.value == value && t.state).Select(t => t.state).Distinct().ToList();
            UnityEditPlan.Need(controls.Count > 0 && states.Count > 0, "Missing wardrobe menu or FX option.");
            var name = args["name"] == null ? null : UnityEditPlan.Text(args, "name");
            var clip = args["clip"] == null ? null : plan.Target<AnimationClip>(args["clip"]);
            bool setDefault = (bool?)args["makeDefault"] == true;
            UnityEditPlan.Need(setDefault || name != null || clip != null, "No wardrobe change.");
            plan.Before("menu", controls.Select(c => c.control.name).ToArray());
            plan.Before("states", states.Select(s => new { s.name, motion = s.motion ? s.motion.name : null }).ToArray());
            plan.Before("default", context.parameter.defaultValue);
            if (setDefault) plan.EditAsset(context.parametersAsset);
            if (name != null) foreach (var c in controls) plan.EditAsset(c.menu);
            if (name != null || clip != null) plan.EditAsset(context.fxController);
            plan.Apply(() =>
            {
                if (setDefault) SetDefaultValue(context, value);
                if (name != null) RenameOutfit(context, new List<int> { value }, name);
                if (clip != null) foreach (var state in states)
                {
                    Undo.RegisterCompleteObjectUndo(state, UnityEditPlan.Label);
                    state.motion = clip();
                    EditorUtility.SetDirty(state);
                }
            });
            plan.Verify(() => UnityEditPlan.Need((!setDefault || context.parameter.defaultValue == value)
                && (name == null || controls.All(c => c.control.name == name) && states.All(s => s.name == Sanitize(name, "Outfit")))
                && (clip == null || states.All(s => s.motion == clip())), "Wardrobe readback failed."));
        }

        private static void SetDefaultValue(WardrobeContext context, int targetValue)
        {
            if (context.parametersAsset == null || context.parameter == null)
            {
                throw new InvalidOperationException($"Expression parameter '{context.parameterName}' was not found.");
            }
            Undo.RegisterCompleteObjectUndo(context.parametersAsset, "Set wardrobe default value");
            var parameters = context.parametersAsset.parameters?.Where(item => item != null).ToArray() ?? Array.Empty<VRCExpressionParameters.Parameter>();
            foreach (var parameter in parameters)
            {
                if (parameter.name == context.parameterName)
                {
                    parameter.defaultValue = targetValue;
                }
            }
            context.parametersAsset.parameters = parameters;
            EditorUtility.SetDirty(context.parametersAsset);
        }

        private static void DeleteWardrobe(
            VRCAvatarDescriptor descriptor,
            WardrobeContext context,
            bool deleteObjects,
            bool deleteGeneratedAssets)
        {
            var transitions = context.transitions.ToList();
            var targetStates = transitions.Select(item => item.state).Where(item => item != null).Distinct().ToList();
            var objectPaths = CollectOnObjects(transitions);

            RemoveExpressionParameter(context);
            RemoveMenuControls(context, _item => true);
            RemoveTransitions(context, transitions);
            RemoveUnsharedStates(context, targetStates);
            RemoveEmptyWardrobeLayers(context);
            HandleObjects(descriptor, objectPaths, deleteObjects, false);
            DeleteStateClipAssets(context, targetStates, deleteGeneratedAssets);
        }

        private static void RemoveExpressionParameter(WardrobeContext context)
        {
            if (context.parametersAsset == null || context.parametersAsset.parameters == null)
            {
                return;
            }
            var before = context.parametersAsset.parameters.Length;
            var remaining = context.parametersAsset.parameters
                .Where(item => item != null && item.name != context.parameterName)
                .ToArray();
            if (remaining.Length == before)
            {
                return;
            }
            Undo.RegisterCompleteObjectUndo(context.parametersAsset, "Remove wardrobe expression parameter");
            context.parametersAsset.parameters = remaining;
            EditorUtility.SetDirty(context.parametersAsset);
        }

        private static void RemoveMenuControls(WardrobeContext context, Func<MenuControlRef, bool> predicate)
        {
            foreach (var group in context.menuControls.Where(predicate).GroupBy(item => item.menu))
            {
                var menu = group.Key;
                if (menu?.controls == null)
                {
                    continue;
                }
                Undo.RegisterCompleteObjectUndo(menu, "Remove wardrobe menu control");
                foreach (var item in group.OrderByDescending(item => item.index))
                {
                    if (item.index >= 0 && item.index < menu.controls.Count)
                    {
                        menu.controls.RemoveAt(item.index);
                    }
                }
                EditorUtility.SetDirty(menu);
            }
        }

        private static void RemoveTransitions(WardrobeContext context, List<TransitionRef> transitions)
        {
            foreach (var group in transitions.GroupBy(item => item.machine))
            {
                var machine = group.Key;
                if (machine == null)
                {
                    continue;
                }
                Undo.RegisterCompleteObjectUndo(machine, "Remove wardrobe FX transition");
                foreach (var item in group)
                {
                    machine.RemoveAnyStateTransition(item.transition);
                }
                EditorUtility.SetDirty(machine);
            }
            foreach (var item in transitions)
            {
                context.transitions.Remove(item);
            }
            if (context.fxController != null)
            {
                Undo.RegisterCompleteObjectUndo(context.fxController, "Remove wardrobe FX transition");
                EditorUtility.SetDirty(context.fxController);
            }
        }

        private static void RemoveUnsharedStates(WardrobeContext context, List<AnimatorState> states)
        {
            foreach (var state in states.Distinct())
            {
                if (state == null)
                {
                    continue;
                }
                if (ContextHasTransitionToState(context, state))
                {
                    continue;
                }
                var owner = context.states.FirstOrDefault(item => item.state == state)?.machine;
                if (owner == null)
                {
                    continue;
                }
                Undo.RegisterCompleteObjectUndo(owner, "Remove wardrobe FX state");
                owner.RemoveState(state);
                EditorUtility.SetDirty(owner);
            }
        }

        private static bool ContextHasTransitionToState(WardrobeContext context, AnimatorState state)
        {
            return context.transitions.Any(item => item.transition != null && item.transition.destinationState == state);
        }

        private static void RemoveEmptyWardrobeLayers(WardrobeContext context)
        {
            if (context.fxController == null)
            {
                return;
            }
            var layers = context.fxController.layers;
            for (var index = layers.Length - 1; index >= 0; index--)
            {
                var layer = layers[index];
                if (layer == null || layer.stateMachine == null)
                {
                    continue;
                }
                var hasWardrobeParam = LayerHasEquals(layer.stateMachine, context.parameterName);
                if (hasWardrobeParam)
                {
                    continue;
                }
                var lookedLikeWardrobe = string.Equals(layer.name, context.parameterName, StringComparison.Ordinal)
                    || context.layersWithWardrobeEquals.Any(item => ReferenceEquals(item.stateMachine, layer.stateMachine));
                if (!lookedLikeWardrobe)
                {
                    continue;
                }
                if (LayerHasAnyAnyStateTransition(layer.stateMachine))
                {
                    continue;
                }
                Undo.RegisterCompleteObjectUndo(context.fxController, "Remove wardrobe FX layer");
                context.fxController.RemoveLayer(index);
                EditorUtility.SetDirty(context.fxController);
            }
        }

        private static void HandleObjects(
            VRCAvatarDescriptor descriptor,
            List<string> objectPaths,
            bool deleteObjects,
            bool deactivateObjects)
        {
            if (!deleteObjects && !deactivateObjects) return;
            foreach (var path in objectPaths.Distinct().OrderBy(item => item, StringComparer.Ordinal))
            {
                var transform = ResolveUnderRoot(descriptor.transform, path);
                if (transform == null || transform == descriptor.transform)
                {
                    continue;
                }
                if (deleteObjects)
                {
                    Undo.DestroyObjectImmediate(transform.gameObject);
                    continue;
                }
                if (deactivateObjects && transform.gameObject.activeSelf)
                {
                    Undo.RecordObject(transform.gameObject, "Deactivate removed wardrobe outfit object");
                    transform.gameObject.SetActive(false);
                    EditorUtility.SetDirty(transform.gameObject);
                }
            }
        }

        private static void DeleteStateClipAssets(WardrobeContext context, List<AnimatorState> states, bool deleteGeneratedAssets)
        {
            if (!deleteGeneratedAssets)
            {
                return;
            }
            foreach (var path in states
                .Where(item => item != null && !ContextHasTransitionToState(context, item))
                .Select(item => item?.motion as AnimationClip)
                .Where(item => item != null)
                .Select(AssetDatabase.GetAssetPath)
                .Where(item => !string.IsNullOrWhiteSpace(item))
                .Distinct())
            {
                AssetDatabase.DeleteAsset(path);
            }
        }

        private static WardrobeContext BuildContext(VRCAvatarDescriptor descriptor, string parameterName)
        {
            var context = new WardrobeContext
            {
                descriptor = descriptor,
                parameterName = parameterName,
                parametersAsset = descriptor.expressionParameters,
                rootMenu = descriptor.expressionsMenu,
                fxController = GetFxController(descriptor)
            };

            if (context.parametersAsset != null && context.parametersAsset.parameters != null)
            {
                context.parameter = context.parametersAsset.parameters.FirstOrDefault(item =>
                    item != null && item.name == parameterName && item.valueType == VRCExpressionParameters.ValueType.Int);
            }
            if (context.parameter == null)
            {
                throw new InvalidOperationException($"Int expression parameter '{parameterName}' was not found.");
            }

            CollectMenuControls(context.rootMenu, "", parameterName, context.menuControls, new HashSet<int>(), 0);
            if (context.fxController != null)
            {
                var layers = context.fxController.layers;
                for (var index = 0; index < layers.Length; index++)
                {
                    var layer = layers[index];
                    if (layer == null || layer.stateMachine == null)
                    {
                        continue;
                    }
                    CollectStates(layer.stateMachine, context.states);
                    var before = context.transitions.Count;
                    CollectTransitions(layer.stateMachine, index, layer.name ?? "", parameterName, context.transitions);
                    if (context.transitions.Count > before)
                    {
                        context.layersWithWardrobeEquals.Add(layer);
                    }
                }
            }
            if (context.menuControls.Count == 0 && context.transitions.Count == 0)
            {
                throw new InvalidOperationException($"Parameter '{parameterName}' exists, but no wardrobe menu toggles or FX Any-State Equals bindings were found.");
            }
            return context;
        }

        private static List<int> ResolveRequiredTargetValues(JObject @params, WardrobeContext context, string targetName, bool allowMany)
        {
            var values = ReadIntArray(@params, "targetValues", "target_values", "values");
            var targetValue = @params["targetValue"] ?? @params["target_value"] ?? @params["outfitValue"] ?? @params["outfit_value"] ?? @params["value"];
            if (targetValue != null)
            {
                values.Add(targetValue.Value<int>());
            }
            if (values.Count == 0 && !string.IsNullOrWhiteSpace(targetName))
            {
                values.AddRange(context.menuControls
                    .Where(item => string.Equals(item.control.name, targetName, StringComparison.Ordinal))
                    .Select(item => item.value));
                values.AddRange(context.transitions
                    .Where(item => item.state != null && string.Equals(item.state.name, targetName, StringComparison.Ordinal))
                    .Select(item => item.value));
            }
            values = values.Distinct().OrderBy(item => item).ToList();
            if (values.Count == 0)
            {
                throw new InvalidOperationException("Target outfit value or outfitName is required.");
            }
            if (!allowMany && values.Count > 1)
            {
                throw new InvalidOperationException("Target matched multiple outfit values. Pass targetValue explicitly.");
            }
            var available = new HashSet<int>(context.AllValues());
            foreach (var value in values)
            {
                if (!available.Contains(value))
                {
                    throw new InvalidOperationException($"Wardrobe value {value} was not found for '{context.parameterName}'.");
                }
            }
            return values;
        }

        private static List<string> CollectOnObjects(List<TransitionRef> transitions)
        {
            var result = new SortedSet<string>(StringComparer.Ordinal);
            foreach (var transition in transitions)
            {
                var clip = transition.state?.motion as AnimationClip;
                foreach (var item in ReadClipObjects(clip, active: true))
                {
                    result.Add(item);
                }
            }
            return result.ToList();
        }

        private static IEnumerable<string> ReadClipObjects(AnimationClip clip, bool active)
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
                var isActive = curve.keys[curve.length - 1].value >= 0.5f;
                if (isActive == active)
                {
                    yield return binding.path;
                }
            }
        }

        private static void CollectMenuControls(
            VRCExpressionsMenu menu,
            string parentPath,
            string parameterName,
            List<MenuControlRef> sink,
            HashSet<int> visited,
            int depth)
        {
            if (menu == null || depth > 8 || menu.controls == null || !visited.Add(menu.GetInstanceID()))
            {
                return;
            }
            for (var index = 0; index < menu.controls.Count; index++)
            {
                var control = menu.controls[index];
                if (control == null)
                {
                    continue;
                }
                var name = control.name ?? "";
                var path = string.IsNullOrWhiteSpace(parentPath) ? name : $"{parentPath}/{name}";
                if (control.parameter != null && string.Equals(control.parameter.name, parameterName, StringComparison.Ordinal))
                {
                    sink.Add(new MenuControlRef
                    {
                        menu = menu,
                        control = control,
                        index = index,
                        value = Mathf.RoundToInt(control.value),
                        menuPath = path,
                        depth = depth
                    });
                }
                if (control.type == VRCExpressionsMenu.Control.ControlType.SubMenu && control.subMenu != null)
                {
                    CollectMenuControls(control.subMenu, path, parameterName, sink, visited, depth + 1);
                }
            }
        }

        private static void CollectStates(AnimatorStateMachine machine, List<StateRef> sink)
        {
            if (machine == null)
            {
                return;
            }
            foreach (var child in machine.states)
            {
                if (child.state != null)
                {
                    sink.Add(new StateRef { machine = machine, state = child.state });
                }
            }
            foreach (var child in machine.stateMachines)
            {
                CollectStates(child.stateMachine, sink);
            }
        }

        private static void CollectTransitions(
            AnimatorStateMachine machine,
            int layerIndex,
            string layerName,
            string parameterName,
            List<TransitionRef> sink)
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
                foreach (var condition in transition.conditions)
                {
                    if (condition.mode == AnimatorConditionMode.Equals
                        && string.Equals(condition.parameter, parameterName, StringComparison.Ordinal))
                    {
                        sink.Add(new TransitionRef
                        {
                            layerIndex = layerIndex,
                            layerName = layerName,
                            machine = machine,
                            transition = transition,
                            state = transition.destinationState,
                            value = Mathf.RoundToInt(condition.threshold)
                        });
                    }
                }
            }
            foreach (var child in machine.stateMachines)
            {
                CollectTransitions(child.stateMachine, layerIndex, layerName, parameterName, sink);
            }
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
                if (transition.conditions.Any(condition =>
                    condition.mode == AnimatorConditionMode.Equals
                    && string.Equals(condition.parameter, parameterName, StringComparison.Ordinal)))
                {
                    return true;
                }
            }
            return machine.stateMachines.Any(child => LayerHasEquals(child.stateMachine, parameterName));
        }

        private static bool LayerHasAnyAnyStateTransition(AnimatorStateMachine machine)
        {
            if (machine == null)
            {
                return false;
            }
            if ((machine.anyStateTransitions?.Length ?? 0) > 0)
            {
                return true;
            }
            return machine.stateMachines.Any(child => LayerHasAnyAnyStateTransition(child.stateMachine));
        }

        private static VRCExpressionsMenu EnsureMenuHasRoom(VRCExpressionsMenu menu, string assetDir, Queue<string> plannedMenuPaths)
        {
            if (menu.controls == null)
            {
                menu.controls = new List<VRCExpressionsMenu.Control>();
            }
            if (menu.controls.Count < VRCExpressionsMenu.MAX_CONTROLS)
            {
                return menu;
            }

            if (plannedMenuPaths.Count == 0) throw new InvalidOperationException("Wardrobe menu creation differs from the preview plan.");
            AvatarAuthoringCrudCore.EnsureAssetFolder(assetDir);
            var subMenu = ScriptableObject.CreateInstance<VRCExpressionsMenu>();
            subMenu.controls = new List<VRCExpressionsMenu.Control>();
            var subPath = GeneratedAssetPaths.ValidateNewAssetPath(plannedMenuPaths.Dequeue());
            AssetDatabase.CreateAsset(subMenu, subPath);
            Undo.RegisterCreatedObjectUndo(subMenu, "Create wardrobe reorder submenu");
            Undo.RegisterCompleteObjectUndo(menu, "Create wardrobe reorder submenu");
            while (menu.controls.Count >= VRCExpressionsMenu.MAX_CONTROLS && menu.controls.Count > 0)
            {
                var moved = menu.controls[menu.controls.Count - 1];
                menu.controls.RemoveAt(menu.controls.Count - 1);
                subMenu.controls.Insert(0, moved);
            }
            menu.controls.Add(new VRCExpressionsMenu.Control
            {
                name = "More",
                type = VRCExpressionsMenu.Control.ControlType.SubMenu,
                subMenu = subMenu
            });
            EditorUtility.SetDirty(menu);
            EditorUtility.SetDirty(subMenu);
            return subMenu;
        }

        private static AnimatorController GetFxController(VRCAvatarDescriptor descriptor)
        {
            return AvatarAuthoringCrudCore.GetFxController(descriptor);
        }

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
            return (value ?? "").Replace("\\", "/").Trim().Trim('/');
        }

        private static string Sanitize(string value, string fallback)
        {
            var cleaned = new string((value ?? "").Select(c => char.IsLetterOrDigit(c) || c == '_' ? c : '_').ToArray()).Trim('_');
            return string.IsNullOrWhiteSpace(cleaned) ? fallback : cleaned;
        }

        private static string NormalizeAction(string value)
        {
            var normalized = (value ?? "").Trim().ToLowerInvariant().Replace("-", "_");
            if (normalized == "remove" || normalized == "delete_outfit")
            {
                return "remove_outfit";
            }
            if (normalized == "rename")
            {
                return "rename_outfit";
            }
            if (normalized == "reorder" || normalized == "sort")
            {
                return "reorder_outfits";
            }
            if (normalized == "default")
            {
                return "set_default";
            }
            if (normalized == "remove_wardrobe")
            {
                return "delete_wardrobe";
            }
            return normalized;
        }

        private static string FirstNonEmpty(params string[] values)
        {
            foreach (var value in values)
            {
                if (!string.IsNullOrWhiteSpace(value))
                {
                    return value.Trim();
                }
            }
            return "";
        }

        private static List<int> ReadIntArray(JObject @params, params string[] keys)
        {
            var result = new List<int>();
            foreach (var key in keys)
            {
                if (@params[key] is JArray array)
                {
                    foreach (var item in array)
                    {
                        if (item != null)
                        {
                            result.Add(item.Value<int>());
                        }
                    }
                }
                else if (@params[key] != null)
                {
                    var raw = @params[key].ToString();
                    foreach (var part in raw.Split(new[] { ',', ';', ' ' }, StringSplitOptions.RemoveEmptyEntries))
                    {
                        if (int.TryParse(part.Trim(), out var parsed))
                        {
                            result.Add(parsed);
                        }
                    }
                }
            }
            return result.Distinct().ToList();
        }

        private class WardrobeManagePlan
        {
            public string action;
            public string avatarPath;
            public string avatarName;
            public string parameterName;
            public List<int> targetValues;
            public string newName;
            public bool deleteObjects;
            public bool deactivateObjects;
            public bool deleteGeneratedAssets;
            public string menuAssetDir;
            public List<string> newMenuAssetPaths;
            public List<MenuControlPlan> affectedMenuControls;
            public List<string> affectedFxStates;
            public List<string> affectedObjects;
            public List<string> affectedFxLayers;
            public List<string> warnings;
        }

        private class MenuControlPlan
        {
            public string menuPath;
            public int value;
            public string name;
        }

        private class WardrobeContext
        {
            public VRCAvatarDescriptor descriptor;
            public string parameterName;
            public VRCExpressionParameters parametersAsset;
            public VRCExpressionParameters.Parameter parameter;
            public VRCExpressionsMenu rootMenu;
            public AnimatorController fxController;
            public readonly List<MenuControlRef> menuControls = new List<MenuControlRef>();
            public readonly List<StateRef> states = new List<StateRef>();
            public readonly List<TransitionRef> transitions = new List<TransitionRef>();
            public readonly List<AnimatorControllerLayer> layersWithWardrobeEquals = new List<AnimatorControllerLayer>();

            public IEnumerable<int> AllValues()
            {
                return menuControls.Select(item => item.value)
                    .Concat(transitions.Select(item => item.value))
                    .Distinct()
                    .OrderBy(item => item);
            }
        }

        private class MenuControlRef
        {
            public VRCExpressionsMenu menu;
            public VRCExpressionsMenu.Control control;
            public int index;
            public int value;
            public string menuPath;
            public int depth;
        }

        private class StateRef
        {
            public AnimatorStateMachine machine;
            public AnimatorState state;
        }

        private class TransitionRef
        {
            public int layerIndex;
            public string layerName;
            public AnimatorStateMachine machine;
            public AnimatorStateTransition transition;
            public AnimatorState state;
            public int value;
        }
    }
}
