using System;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using Newtonsoft.Json.Serialization;
using UnityEditor;
using UnityEngine;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    // Writes the commonly-used Modular Avatar components onto a scene object via
    // reflection, so VRCForge never takes a hard compile-time dependency on the MA
    // package. Handles the parts the generic component CRUD cannot:
    //   - resolves MA's AvatarObjectReference fields (e.g. MergeArmature.mergeTarget,
    //     BoneProxy.target) from a scene-object path by invoking AvatarObjectReference.Set,
    //   - loads UnityEngine.Object asset/scene references by member type (e.g.
    //     MenuInstaller.menuToAppend = a VRCExpressionsMenu asset),
    //   - sets scalar/enum/string fields by name.
    // Friendly type aliases (MergeArmature, BoneProxy, MenuInstaller, MergeAnimator,
    // Parameters) map to nadena.dev.modular_avatar.core.* ; a fully-qualified type
    // name is also accepted. Add is the default; update requires explicit component
    // identity. Both operations are Undo-registered.
    // Supports preview.
    [VRCForgeCommand(
        toolId: "vrc_add_modular_avatar_component",
        PreviewMode = VRCForgePreviewMode.Explicit,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = AvatarCommandDescriptions.AddModularAvatarComponent
    )]
    public static class MAComponentWriter
    {
        public class Parameters
        {
            [VRCForgeInput("Full hierarchy path of the scene object that receives the component.", IsRequired = true)]
            public string gameObjectPath { get; set; } = "";
            [VRCForgeInput("Supported Modular Avatar alias or fully qualified nadena.dev component type.", IsRequired = true)]
            public string componentType { get; set; } = "";
            [VRCForgeInput("Optional avatar root path used to resolve object references.", IsRequired = false)]
            public string avatarPath { get; set; } = "";
            [VRCForgeInput("Component reference member names mapped to scene or asset paths.", IsRequired = false)]
            public JObject references { get; set; } = new JObject();
            [VRCForgeInput("Writable member names mapped to scalar, enum, object or array values. Inspect the component's fields schema first; nested AvatarObjectReference uses {referencePath: scene path}, and Unity object references use path strings.", IsRequired = false)]
            public JObject fields { get; set; } = new JObject();
            [VRCForgeInput("Report the add plan without modifying the scene.", IsRequired = false)]
            public bool? preview { get; set; } = false;
            [VRCForgeInput("Permit adding another component when the same type already exists.", IsRequired = false)]
            public bool? allowDuplicate { get; set; } = false;
            [VRCForgeInput("Operation: add (default) or update one existing component at componentIndex.", IsRequired = false)]
            public string action { get; set; } = "add";
            [VRCForgeInput("Exact zero-based component index for action=update; required for update and defaults to 0 for add.", IsRequired = false)]
            public int? componentIndex { get; set; } = 0;
            [VRCForgeInput("Exact GlobalObjectId of the existing component for action=update.", IsRequired = false)]
            public string expectedComponentGlobalObjectId { get; set; } = "";
            [VRCForgeInput("Save the target scene after a successful write.", IsRequired = false)]
            public bool? saveScene { get; set; } = false;
        }

        public const string ToolName = "vrc_add_modular_avatar_component";

        private const string MaNamespace = "nadena.dev.modular_avatar.core.";

        private static readonly Dictionary<string, string> Aliases = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase)
        {
            { "MergeArmature", MaNamespace + "ModularAvatarMergeArmature" },
            { "ModularAvatarMergeArmature", MaNamespace + "ModularAvatarMergeArmature" },
            { "BoneProxy", MaNamespace + "ModularAvatarBoneProxy" },
            { "ModularAvatarBoneProxy", MaNamespace + "ModularAvatarBoneProxy" },
            { "MenuInstaller", MaNamespace + "ModularAvatarMenuInstaller" },
            { "ModularAvatarMenuInstaller", MaNamespace + "ModularAvatarMenuInstaller" },
            { "MergeAnimator", MaNamespace + "ModularAvatarMergeAnimator" },
            { "ModularAvatarMergeAnimator", MaNamespace + "ModularAvatarMergeAnimator" },
            { "Parameters", MaNamespace + "ModularAvatarParameters" },
            { "ModularAvatarParameters", MaNamespace + "ModularAvatarParameters" },
            { "MenuItem", MaNamespace + "ModularAvatarMenuItem" },
            { "ModularAvatarMenuItem", MaNamespace + "ModularAvatarMenuItem" },
        };

        public static object HandleCommand(JObject @params)
        {
            try
            {
                @params = @params ?? new JObject();
                var gameObjectPath = @params["gameObjectPath"]?.ToString() ?? @params["targetPath"]?.ToString() ?? string.Empty;
                var componentTypeInput = (@params["componentType"]?.ToString() ?? string.Empty).Trim();
                var avatarPath = @params["avatarPath"]?.ToString() ?? string.Empty;
                var preview = @params["preview"] != null && @params["preview"].ToObject<bool>();
                var allowDuplicate = @params["allowDuplicate"] != null && @params["allowDuplicate"].ToObject<bool>();
                var action = (@params["action"]?.ToString() ?? "add").Trim().ToLowerInvariant();
                if (action != "add" && action != "update")
                {
                    return VRCForgeToolResult.Failed("action must be 'add' or 'update'.");
                }
                var updateExisting = action == "update";
                var componentIndexToken = @params["componentIndex"];
                if (updateExisting && (componentIndexToken == null || componentIndexToken.Type != JTokenType.Integer))
                {
                    return VRCForgeToolResult.Failed("action=update requires an integer componentIndex.");
                }
                var componentIndex = componentIndexToken?.ToObject<int>() ?? 0;
                var expectedComponentGlobalObjectId = (@params["expectedComponentGlobalObjectId"]?.ToString() ?? string.Empty).Trim();
                var saveSceneToken = @params["saveScene"] ?? @params["save_scene"];
                var saveScene = saveSceneToken != null
                    && saveSceneToken.Type != JTokenType.Null
                    && saveSceneToken.ToObject<bool>();

                if (string.IsNullOrWhiteSpace(gameObjectPath))
                {
                    return VRCForgeToolResult.Failed("Missing required parameter: gameObjectPath (the scene object to add the Modular Avatar component to).");
                }
                if (string.IsNullOrWhiteSpace(componentTypeInput))
                {
                    return VRCForgeToolResult.Failed(
                        "Missing required parameter: componentType. Use one of: "
                        + string.Join(", ", Aliases.Keys.Where(k => k.StartsWith("M", StringComparison.Ordinal) == false || !k.StartsWith("Modular", StringComparison.Ordinal)))
                        + " (or a fully-qualified nadena.dev type).");
                }

                // Resolve MA presence + the target component type.
                if (FindType(MaNamespace + "ModularAvatarMergeArmature") == null)
                {
                    return VRCForgeToolResult.Failed("Modular Avatar runtime types were not found. Install the Modular Avatar package first.");
                }
                var resolvedTypeName = Aliases.TryGetValue(componentTypeInput, out var mapped) ? mapped : componentTypeInput;
                var componentType = FindType(resolvedTypeName) ?? FindType(MaNamespace + componentTypeInput);
                if (componentType == null || !typeof(Component).IsAssignableFrom(componentType))
                {
                    return VRCForgeToolResult.Failed(
                        $"Modular Avatar component type not found: '{componentTypeInput}'. Supported aliases: MergeArmature, BoneProxy, MenuInstaller, MergeAnimator, Parameters, MenuItem (or a fully-qualified nadena.dev type).");
                }

                // Resolve target object (and the avatar root used for reference resolution).
                var avatarRoot = ResolveAvatarRoot(avatarPath);
                var target = ResolveSceneObject(gameObjectPath, avatarRoot);
                if (target == null)
                {
                    return VRCForgeToolResult.Failed($"Target GameObject not found in the loaded scene(s): '{gameObjectPath}'.");
                }
                var targetPath = GetTransformPath(target.transform);
                if (avatarRoot == null)
                {
                    avatarRoot = FindAvatarRootFor(target.transform);
                }

                var existing = target.GetComponents(componentType).Length;
                if (componentIndex < 0 || (updateExisting && componentIndex >= existing))
                {
                    return VRCForgeToolResult.Failed($"componentIndex {componentIndex} is not valid for {componentType.Name} on '{target.name}'.");
                }
                if (updateExisting && string.IsNullOrWhiteSpace(expectedComponentGlobalObjectId))
                {
                    return VRCForgeToolResult.Failed("updateExisting requires expectedComponentGlobalObjectId.");
                }
                if (updateExisting && allowDuplicate)
                {
                    return VRCForgeToolResult.Failed("action=update cannot be combined with allowDuplicate=true.");
                }
                if (updateExisting)
                {
                    var existingComponent = target.GetComponents(componentType)[componentIndex];
                    var actualComponentGlobalObjectId = GlobalObjectId.GetGlobalObjectIdSlow(existingComponent).ToString();
                    if (!string.Equals(actualComponentGlobalObjectId, expectedComponentGlobalObjectId, StringComparison.Ordinal))
                    {
                        return VRCForgeToolResult.Failed("The existing Modular Avatar component identity changed before configuration.");
                    }
                }
                var warnings = new List<string>();
                if (!updateExisting && existing > 0 && !allowDuplicate)
                {
                    return VRCForgeToolResult.Completed(
                        $"'{target.name}' already has {existing} {componentType.Name} component(s); skipped (pass allowDuplicate=true to add another).",
                        new
                        {
                            ok = true,
                            preview,
                            action = "add_modular_avatar_component",
                            skipped = true,
                            reason = "component_exists",
                            gameObjectPath = targetPath,
                            componentType = componentType.FullName,
                            existingCount = existing,
                            componentIndex,
                            saveScene,
                            sceneSaved = false,
                            sceneDirty = target.scene.IsValid() && target.scene.isDirty
                        });
                }

                // Plan field + reference assignments (resolve everything before mutating).
                var references = @params["references"] as JObject ?? new JObject();
                var fields = @params["fields"] as JObject ?? new JObject();
                if (updateExisting && references.Count == 0 && fields.Count == 0)
                {
                    return VRCForgeToolResult.Failed("action=update requires at least one field or reference assignment.");
                }
                var refPlan = new List<AssignmentPlan>();
                var fieldPlan = new List<AssignmentPlan>();
                JArray retainedBindings = null;

                foreach (var pair in references)
                {
                    var member = ResolveMember(componentType, pair.Key);
                    if (member == null)
                    {
                        return VRCForgeToolResult.Failed($"Reference field '{pair.Key}' not found on {componentType.Name}.");
                    }
                    var memberType = GetMemberType(member);
                    var pathValue = pair.Value?.ToString() ?? string.Empty;
                    var kind = ClassifyReference(memberType);
                    if (kind == ReferenceKind.Unsupported)
                    {
                        return VRCForgeToolResult.Failed($"Field '{pair.Key}' on {componentType.Name} is type '{memberType.Name}', which is not a supported reference type.");
                    }
                    var assignment = new AssignmentPlan { member = member, memberType = memberType, raw = pathValue, kind = kind };
                    if (!TryResolveReference(assignment, avatarRoot, out var referenceError))
                    {
                        return VRCForgeToolResult.Failed(referenceError);
                    }
                    refPlan.Add(assignment);
                }

                foreach (var pair in fields)
                {
                    var member = ResolveMember(componentType, pair.Key);
                    if (member == null)
                    {
                        return VRCForgeToolResult.Failed($"Field '{pair.Key}' not found on {componentType.Name}.");
                    }
                    if (!CanWriteMember(member))
                    {
                        return VRCForgeToolResult.Failed($"Field '{pair.Key}' on {componentType.Name} is read-only.");
                    }
                    var assignment = new AssignmentPlan { member = member, memberType = GetMemberType(member), token = pair.Value };
                    try
                    {
                        assignment.convertedValue = ConvertScalar(
                            pair.Value,
                            assignment.memberType,
                            avatarRoot,
                            "fields." + pair.Key);
                        if (updateExisting && componentType.FullName == MaNamespace + "ModularAvatarBlendshapeSync"
                            && member.Name == "Bindings")
                        {
                            var component = target.GetComponents(componentType)[componentIndex];
                            retainedBindings = MergeSyncBindings(component, assignment);
                        }
                    }
                    catch (Exception ex)
                    {
                        return VRCForgeToolResult.FailedWithException($"Could not convert field '{pair.Key}' to {assignment.memberType.Name}: {ex.Message}", ex);
                    }
                    fieldPlan.Add(assignment);
                }

                if (preview)
                {
                    var refDesc = refPlan.Select(p => new { field = p.member.Name, type = p.memberType.Name, path = p.raw, resolved = p.resolvedDisplay, kind = p.kind.ToString() }).ToList();
                    var fieldDesc = fieldPlan.Select(p => new { field = p.member.Name, type = p.memberType.Name, value = p.token?.ToString() }).ToList();
                    return VRCForgeToolResult.Completed(
                        $"Preview: would {(updateExisting ? "update" : "add")} {componentType.Name} on '{target.name}'.",
                        new
                        {
                            ok = true,
                            preview = true,
                            action = "add_modular_avatar_component",
                            operation = action,
                            gameObjectPath = targetPath,
                            avatarPath = avatarRoot != null ? GetTransformPath(avatarRoot) : null,
                            componentType = componentType.FullName,
                            componentIndex,
                            expectedComponentGlobalObjectId = updateExisting ? expectedComponentGlobalObjectId : null,
                            existingCount = existing,
                            saveScene,
                            sceneSaved = false,
                            sceneDirty = target.scene.IsValid() && target.scene.isDirty,
                            references = refDesc,
                            fields = fieldDesc,
                            retainedBindings,
                            warnings
                        });
                }

                // ---- APPLY -------------------------------------------------------
                var before = DescribeComponents(target, componentType);
                var targetScene = target.scene;
                var sceneWasDirty = targetScene.IsValid() && targetScene.isDirty;
                Undo.IncrementCurrentGroup();
                var undoGroup = Undo.GetCurrentGroup();
                Undo.SetCurrentGroupName($"VRCForge: {(updateExisting ? "Update" : "Add")} Modular Avatar {componentType.Name}");
                var appliedRefs = new List<object>();
                var appliedFields = new List<object>();
                SceneMutationJournal.SerializedStateSnapshot beforeSerializedState = null;
                try
                {
                    var component = updateExisting
                        ? target.GetComponents(componentType)[componentIndex]
                        : Undo.AddComponent(target, componentType);
                    if (component == null)
                    {
                        throw new InvalidOperationException($"Failed to resolve {componentType.Name} on '{target.name}'.");
                    }
                    if (updateExisting)
                    {
                        beforeSerializedState = SceneMutationJournal.CaptureSerializedComponent(component);
                    }
                    Undo.RegisterCompleteObjectUndo(component, $"{(updateExisting ? "Update" : "Configure")} {componentType.Name}");

                    foreach (var plan in refPlan)
                    {
                        ApplyReference(component, plan);
                        appliedRefs.Add(new { field = plan.member.Name, resolved = plan.resolvedDisplay });
                    }

                    foreach (var plan in fieldPlan)
                    {
                        SetMemberValue(component, plan.member, plan.convertedValue);
                        appliedFields.Add(new { field = plan.member.Name, set = true, value = plan.token?.ToString() });
                    }

                    EditorUtility.SetDirty(component);
                    if (targetScene.IsValid())
                    {
                        UnityEditor.SceneManagement.EditorSceneManager.MarkSceneDirty(targetScene);
                    }
                }
                catch (Exception ex)
                {
                    Undo.RevertAllDownToGroup(undoGroup);
                    if (targetScene.IsValid())
                    {
                        if (sceneWasDirty)
                        {
                            UnityEditor.SceneManagement.EditorSceneManager.MarkSceneDirty(targetScene);
                        }
                    }
                    return VRCForgeToolResult.FailedWithException($"Could not configure {componentType.Name}; the added component was rolled back: {ex.Message}", ex);
                }

                Undo.CollapseUndoOperations(undoGroup);
                target = ResolveSceneObject(targetPath, avatarRoot);
                if (target == null)
                {
                    throw new InvalidOperationException($"Could not re-read target GameObject after adding {componentType.Name}: '{targetPath}'.");
                }
                var after = DescribeComponents(target, componentType);
                var resolvedComponentIndex = updateExisting ? componentIndex : existing;
                var resolvedComponents = target.GetComponents(componentType);
                if (resolvedComponentIndex < 0 || resolvedComponentIndex >= resolvedComponents.Length)
                {
                    throw new InvalidOperationException($"Could not resolve the persisted {componentType.Name} component index {resolvedComponentIndex}.");
                }
                var persistedComponent = resolvedComponents[resolvedComponentIndex];
                var journalEntryId = updateExisting
                    ? SceneMutationJournal.RecordComponentSerializedDiff(
                        ToolName,
                        $"Update {componentType.Name}",
                        targetScene,
                        persistedComponent,
                        beforeSerializedState)
                    : SceneMutationJournal.RecordCreatedComponent(
                        ToolName,
                        $"Add {componentType.Name}",
                        targetScene,
                        target,
                        persistedComponent);
                var componentGlobalObjectId = GlobalObjectId.GetGlobalObjectIdSlow(
                    persistedComponent).ToString();

                return VRCForgeToolResult.Completed(
                    $"{(updateExisting ? "Updated" : "Added")} {componentType.Name} on '{target.name}'（{SceneObjectCopyCore.SceneNotSavedNotice}）.",
                    new
                    {
                        ok = true,
                        preview = false,
                        action = "add_modular_avatar_component",
                        operation = action,
                        gameObjectPath = targetPath,
                        avatarPath = avatarRoot != null ? GetTransformPath(avatarRoot) : null,
                        componentType = componentType.FullName,
                        componentIndex = resolvedComponentIndex,
                        componentGlobalObjectId,
                        expectedComponentGlobalObjectId = updateExisting ? expectedComponentGlobalObjectId : null,
                        updatedComponent = updateExisting,
                        addedComponent = !updateExisting,
                        sceneMutationJournalId = journalEntryId,
                        coreInstanceId = SceneMutationJournal.EffectiveInstanceId,
                        saveScene = false,
                        saved = false,
                        sceneSaved = false,
                        inMemoryReadback = true,
                        readbackVerified = true,
                        persistedReadback = false,
                        persistenceState = "in_memory",
                        sceneDirty = targetScene.IsValid() && targetScene.isDirty,
                        references = appliedRefs,
                        fields = appliedFields,
                        retainedBindings,
                        warnings,
                        before,
                        after,
                        pending = false,
                        sceneSaveNotice = SceneObjectCopyCore.SceneNotSavedNotice,
                        note = SceneObjectCopyCore.SceneNotSavedNotice
                    });
            }
            catch (Exception ex)
            {
                return VRCForgeToolResult.FailedWithException($"Add Modular Avatar component failed: {ex.Message}\n{ex.StackTrace}", ex);
            }
        }

        // MA drives the local shape, defaulting its name to the remote shape.
        // Keep the original objects for other destinations, including their mesh references.
        private static JArray MergeSyncBindings(Component component, AssignmentPlan plan)
        {
            var changes = plan.convertedValue as System.Collections.IList;
            if (changes == null || changes.Count == 0)
                throw new ArgumentException("Bindings update requires at least one destination.");
            var bindingType = plan.memberType.GetGenericArguments().Single();
            var remote = bindingType.GetField("Blendshape");
            var local = bindingType.GetField("LocalBlendshape");
            var mesh = bindingType.GetField("ReferenceMesh");
            string Destination(object item)
            {
                var name = (string)local.GetValue(item);
                return string.IsNullOrWhiteSpace(name) ? (string)remote.GetValue(item) : name;
            }
            var destinations = new Dictionary<string, int>(StringComparer.Ordinal);
            for (var i = 0; i < changes.Count; i++)
            {
                var item = changes[i];
                if (mesh.GetValue(item) == null || string.IsNullOrWhiteSpace((string)remote.GetValue(item))
                    || destinations.ContainsKey(Destination(item)))
                    throw new ArgumentException("Each binding needs a source mesh, a shape and a unique local destination.");
                destinations.Add(Destination(item), i);
            }
            var validField = bindingType.GetField("RemapCurveIsValid");
            var curveField = bindingType.GetField("RemapCurve");

            var retained = new JArray();
            var merged = (System.Collections.IList)Activator.CreateInstance(plan.memberType);
            foreach (var item in (System.Collections.IList)GetMemberValue(component, plan.member))
            {
                if (destinations.TryGetValue(Destination(item) ?? "", out var index))
                {
                    // A client may resubmit existing pairs without the optional curve.
                    if (curveField != null && validField != null && plan.token[index]["RemapCurve"] == null
                        && plan.token[index]["RemapCurveIsValid"] == null)
                    {
                        var updated = changes[index];
                        curveField.SetValue(updated, curveField.GetValue(item));
                        validField.SetValue(updated, validField.GetValue(item));
                        changes[index] = updated;
                    }
                    continue;
                }
                merged.Add(item);
                var reference = mesh.GetValue(item);
                var preserved = new JObject
                {
                    ["ReferenceMesh"] = reference == null ? null : new JObject
                        { ["referencePath"] = ReadAvatarObjectReferencePath(reference, mesh.FieldType) },
                    ["Blendshape"] = (string)remote.GetValue(item),
                    ["LocalBlendshape"] = (string)local.GetValue(item)
                };
                if (validField?.GetValue(item) is bool valid)
                {
                    preserved["RemapCurveIsValid"] = valid;
                    if (curveField?.GetValue(item) is AnimationCurve curve)
                        preserved["RemapCurve"] = new JObject
                        {
                            ["keys"] = new JArray(curve.keys.Select(key => new JObject
                                { ["time"] = key.time, ["value"] = key.value }))
                        };
                }
                retained.Add(preserved);
            }
            foreach (var item in changes) merged.Add(item);
            plan.convertedValue = merged;
            return retained;
        }

        private static JObject DescribeComponents(GameObject target, Type componentType)
        {
            var components = target.GetComponents(componentType)
                .Where(component => component != null)
                .Select(component => JToken.Parse(EditorJsonUtility.ToJson(component)))
                .ToArray();
            return new JObject
            {
                ["componentType"] = componentType.FullName,
                ["count"] = components.Length,
                ["items"] = new JArray(components)
            };
        }

        internal static object HandleInspectCommand(JObject @params)
        {
            try
            {
                @params = @params ?? new JObject();
                var gameObjectPath = (@params["gameObjectPath"]?.ToString()
                    ?? @params["targetPath"]?.ToString()
                    ?? string.Empty);
                var componentTypeInput = (@params["componentType"]?.ToString() ?? string.Empty).Trim();
                var avatarPath = @params["avatarPath"]?.ToString() ?? string.Empty;

                if (string.IsNullOrWhiteSpace(gameObjectPath))
                {
                    return VRCForgeToolResult.Failed("Missing required parameter: gameObjectPath.");
                }
                if (string.IsNullOrWhiteSpace(componentTypeInput))
                {
                    return VRCForgeToolResult.Failed("Missing required parameter: componentType.");
                }
                if (FindType(MaNamespace + "ModularAvatarMergeArmature") == null)
                {
                    return VRCForgeToolResult.Failed("Modular Avatar runtime types were not found. Install the Modular Avatar package first.");
                }

                var resolvedTypeName = Aliases.TryGetValue(componentTypeInput, out var mapped)
                    ? mapped
                    : componentTypeInput;
                var componentType = FindType(resolvedTypeName) ?? FindType(MaNamespace + componentTypeInput);
                if (componentType == null || !typeof(Component).IsAssignableFrom(componentType))
                {
                    return VRCForgeToolResult.Failed($"Modular Avatar component type not found: '{componentTypeInput}'.");
                }

                var avatarRoot = ResolveAvatarRoot(avatarPath);
                var target = ResolveSceneObject(gameObjectPath, avatarRoot);
                if (target == null)
                {
                    return VRCForgeToolResult.Failed($"Target GameObject not found in the loaded scene(s): '{gameObjectPath}'.");
                }
                if (avatarRoot == null)
                {
                    avatarRoot = FindAvatarRootFor(target.transform);
                }

                var components = target.GetComponents(componentType);
                var references = new List<object>();
                const BindingFlags memberFlags = BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic;
                var referenceMembers = componentType.GetFields(memberFlags)
                    .Cast<MemberInfo>()
                    .Concat(componentType.GetProperties(memberFlags)
                        .Where(property => property.CanRead && property.GetIndexParameters().Length == 0)
                        .Cast<MemberInfo>())
                    .Where(member => GetMemberType(member)?.Name == "AvatarObjectReference")
                    .GroupBy(member => member.Name, StringComparer.Ordinal)
                    .Select(group => group.First())
                    .OrderBy(member => member.Name, StringComparer.Ordinal)
                    .ToList();

                for (var componentIndex = 0; componentIndex < components.Length; componentIndex++)
                {
                    var component = components[componentIndex];
                    foreach (var member in referenceMembers)
                    {
                        var referenceType = GetMemberType(member);
                        var reference = GetMemberValue(component, member);
                        var referencePath = ReadAvatarObjectReferencePath(reference, referenceType);
                        var resolved = ResolveAvatarObjectReference(reference, referenceType, component, avatarRoot, referencePath);
                        references.Add(new
                        {
                            componentIndex,
                            member = member.Name,
                            referencePath,
                            resolved = resolved != null,
                            resolvedPath = resolved != null ? GetTransformPath(resolved.transform) : null
                        });
                    }
                }

                var targetScene = target.scene;
                return VRCForgeToolResult.Completed(
                    $"Inspected {components.Length} {componentType.Name} component(s) on '{target.name}'.",
                    new
                    {
                        ok = true,
                        action = "inspect_modular_avatar_component",
                        gameObjectPath = GetTransformPath(target.transform),
                        avatarPath = avatarRoot != null ? GetTransformPath(avatarRoot) : null,
                        present = components.Length > 0,
                        count = components.Length,
                        type = componentType.FullName,
                        sceneDirty = targetScene.IsValid() && targetScene.isDirty,
                        references,
                        fields = DescribeWritableFields(componentType),
                        nextAction = "Use fields to discover writable member names and nested input shapes. Read a current value with vrcforge_get_property using propertyPath=member name before updating it; arrays supplied to fields replace that member's whole array."
                    });
            }
            catch (Exception ex)
            {
                return VRCForgeToolResult.FailedWithException($"Inspect Modular Avatar component failed: {ex.Message}", ex);
            }
        }

        // --- reference / field application -------------------------------------------

        private enum ReferenceKind { AvatarObjectReference, SceneObject, Asset, Unsupported }

        private static ReferenceKind ClassifyReference(Type memberType)
        {
            if (memberType == null) { return ReferenceKind.Unsupported; }
            if (memberType.Name == "AvatarObjectReference") { return ReferenceKind.AvatarObjectReference; }
            if (typeof(GameObject).IsAssignableFrom(memberType) || typeof(Component).IsAssignableFrom(memberType))
            {
                return ReferenceKind.SceneObject;
            }
            if (typeof(UnityEngine.Object).IsAssignableFrom(memberType))
            {
                return ReferenceKind.Asset;
            }
            return ReferenceKind.Unsupported;
        }

        private static bool TryResolveReference(AssignmentPlan plan, Transform avatarRoot, out string error)
        {
            error = null;
            var fieldName = string.IsNullOrEmpty(plan.fieldPath) ? plan.member.Name : plan.fieldPath;
            switch (plan.kind)
            {
                case ReferenceKind.AvatarObjectReference:
                {
                    var go = ResolveSceneObject(plan.raw, avatarRoot);
                    if (go == null)
                    {
                        error = $"Could not resolve object '{plan.raw}' for AvatarObjectReference field '{fieldName}'.";
                        return false;
                    }
                    plan.resolvedValue = go;
                    plan.resolvedDisplay = GetTransformPath(go.transform);
                    plan.avatarRelativePath = avatarRoot != null
                        ? RelativePath(avatarRoot, go.transform)
                        : plan.resolvedDisplay;
                    return true;
                }
                case ReferenceKind.SceneObject:
                {
                    var go = ResolveSceneObject(plan.raw, avatarRoot);
                    if (go == null)
                    {
                        error = $"Could not resolve scene object '{plan.raw}' for field '{fieldName}'.";
                        return false;
                    }
                    if (typeof(GameObject).IsAssignableFrom(plan.memberType))
                    {
                        plan.resolvedValue = go;
                    }
                    else
                    {
                        var resolvedComponent = go.GetComponent(plan.memberType);
                        if (resolvedComponent == null)
                        {
                            error = $"Scene object '{plan.raw}' has no component of type '{plan.memberType.Name}' for field '{fieldName}'.";
                            return false;
                        }
                        plan.resolvedValue = resolvedComponent;
                    }
                    plan.resolvedDisplay = GetTransformPath(go.transform);
                    return true;
                }
                case ReferenceKind.Asset:
                {
                    var asset = AssetDatabase.LoadAssetAtPath(plan.raw, plan.memberType);
                    if (asset == null)
                    {
                        error = $"Could not load asset '{plan.raw}' as {plan.memberType.Name} for field '{fieldName}'.";
                        return false;
                    }
                    plan.resolvedValue = asset;
                    plan.resolvedDisplay = plan.raw;
                    return true;
                }
                default:
                    error = $"Field '{fieldName}' is not a supported reference type.";
                    return false;
            }
        }

        private static void ApplyReference(Component component, AssignmentPlan plan)
        {
            switch (plan.kind)
            {
                case ReferenceKind.AvatarObjectReference:
                {
                    var go = (GameObject)plan.resolvedValue;
                    var refInstance = GetMemberValue(component, plan.member);
                    if (refInstance == null)
                    {
                        refInstance = Activator.CreateInstance(plan.memberType);
                    }
                    SetAvatarObjectReference(refInstance, plan.memberType, go, plan.avatarRelativePath,
                        string.IsNullOrEmpty(plan.fieldPath) ? plan.member.Name : plan.fieldPath);
                    SetMemberValue(component, plan.member, refInstance);
                    return;
                }
                case ReferenceKind.SceneObject:
                case ReferenceKind.Asset:
                    SetMemberValue(component, plan.member, plan.resolvedValue);
                    return;
                default:
                    throw new InvalidOperationException($"Unsupported reference kind for '{plan.member.Name}'.");
            }
        }

        private static string ReadAvatarObjectReferencePath(object reference, Type referenceType)
        {
            if (reference == null || referenceType == null) { return null; }
            var pathMember = ResolveMember(referenceType, "referencePath");
            if (pathMember == null) { return null; }
            return GetMemberValue(reference, pathMember)?.ToString();
        }

        private static GameObject ResolveAvatarObjectReference(
            object reference,
            Type referenceType,
            Component container,
            Transform avatarRoot,
            string referencePath)
        {
            if (reference == null || referenceType == null || container == null) { return null; }
            var getMethod = referenceType.GetMethods(BindingFlags.Public | BindingFlags.Instance)
                .FirstOrDefault(method => method.Name == "Get"
                    && method.GetParameters().Length == 1
                    && method.GetParameters()[0].ParameterType.IsAssignableFrom(container.GetType())
                    && typeof(GameObject).IsAssignableFrom(method.ReturnType));
            if (getMethod != null)
            {
                return getMethod.Invoke(reference, new object[] { container }) as GameObject;
            }

            if (string.IsNullOrEmpty(referencePath) || avatarRoot == null) { return null; }
            if (referencePath == "$$$AVATAR_ROOT$$$") { return avatarRoot.gameObject; }
            return avatarRoot.Find(NormalizePath(referencePath))?.gameObject;
        }

        private static object ConvertScalar(JToken token, Type targetType, Transform avatarRoot, string fieldPath)
        {
            if (token == null)
            {
                return targetType.IsValueType ? Activator.CreateInstance(targetType) : null;
            }
            if (targetType.IsEnum)
            {
                if (token.Type == JTokenType.Integer) { return Enum.ToObject(targetType, token.ToObject<int>()); }
                return Enum.Parse(targetType, token.ToString(), true);
            }
            if (targetType == typeof(string)) { return token.ToString(); }
            if (targetType == typeof(bool)) { return token.ToObject<bool>(); }
            if (targetType == typeof(int)) { return token.ToObject<int>(); }
            if (targetType == typeof(float)) { return token.ToObject<float>(); }
            if (targetType == typeof(double)) { return token.ToObject<double>(); }
            // Keep Json.NET's ordinary recursive object/list conversion, resolving only
            // typed Unity and MA references through the same preflight resolver as references=.
            var serializer = new JsonSerializer();
            serializer.Converters.Add(new NestedReferenceJsonConverter(avatarRoot, fieldPath));
            using (var reader = token.CreateReader())
            {
                return serializer.Deserialize(reader, targetType);
            }
        }

        private sealed class NestedReferenceJsonConverter : JsonConverter
        {
            private readonly Transform avatarRoot;
            private readonly string baseFieldPath;

            public NestedReferenceJsonConverter(Transform avatarRoot, string baseFieldPath)
            {
                this.avatarRoot = avatarRoot;
                this.baseFieldPath = baseFieldPath;
            }

            public override bool CanConvert(Type objectType)
            {
                return objectType != null
                    && (objectType.Name == "AvatarObjectReference"
                        || typeof(UnityEngine.Object).IsAssignableFrom(objectType));
            }

            public override object ReadJson(JsonReader reader, Type objectType, object existingValue, JsonSerializer serializer)
            {
                if (reader.TokenType == JsonToken.Null) { return null; }

                var fieldPath = ResolveJsonFieldPath(reader.Path);
                if (objectType.Name == "AvatarObjectReference")
                {
                    if (reader.TokenType != JsonToken.StartObject)
                    {
                        throw new JsonSerializationException(
                            $"Expected an object with referencePath for '{fieldPath}', received {reader.TokenType}.");
                    }
                    var json = JObject.Load(reader);
                    var pathToken = json["referencePath"];
                    var rawPath = pathToken?.Type == JTokenType.String ? pathToken.Value<string>() : null;
                    if (string.IsNullOrWhiteSpace(rawPath))
                    {
                        throw new JsonSerializationException(
                            $"AvatarObjectReference '{fieldPath}' requires a non-empty referencePath to an existing scene object.");
                    }

                    var plan = new AssignmentPlan
                    {
                        memberType = objectType,
                        raw = rawPath,
                        kind = ReferenceKind.AvatarObjectReference,
                        fieldPath = fieldPath
                    };
                    if (!TryResolveReference(plan, avatarRoot, out var error))
                    {
                        throw new JsonSerializationException(error);
                    }
                    var reference = Activator.CreateInstance(objectType);
                    SetAvatarObjectReference(reference, objectType, (GameObject)plan.resolvedValue,
                        plan.avatarRelativePath, fieldPath);
                    return reference;
                }

                if (reader.TokenType != JsonToken.String)
                {
                    throw new JsonSerializationException(
                        $"Expected a path string for Unity reference '{fieldPath}' ({objectType.Name}), received {reader.TokenType}.");
                }
                var referencePlan = new AssignmentPlan
                {
                    memberType = objectType,
                    raw = Convert.ToString(reader.Value),
                    kind = ClassifyReference(objectType),
                    fieldPath = fieldPath
                };
                if (!TryResolveReference(referencePlan, avatarRoot, out var referenceError))
                {
                    throw new JsonSerializationException(referenceError);
                }
                return referencePlan.resolvedValue;
            }

            public override void WriteJson(JsonWriter writer, object value, JsonSerializer serializer)
            {
                throw new NotSupportedException("The nested reference converter is only used for field preflight.");
            }

            private string ResolveJsonFieldPath(string readerPath)
            {
                if (string.IsNullOrEmpty(readerPath)) { return baseFieldPath; }
                var root = baseFieldPath.StartsWith("fields.", StringComparison.Ordinal)
                    ? baseFieldPath.Substring("fields.".Length)
                    : baseFieldPath;
                if (readerPath.Equals(root, StringComparison.Ordinal)
                    || readerPath.StartsWith(root + ".", StringComparison.Ordinal)
                    || readerPath.StartsWith(root + "[", StringComparison.Ordinal))
                {
                    return "fields." + readerPath;
                }
                if (readerPath.StartsWith("fields.", StringComparison.Ordinal)) { return readerPath; }
                return baseFieldPath + (readerPath.StartsWith("[", StringComparison.Ordinal) ? string.Empty : ".") + readerPath;
            }
        }

        private static void SetAvatarObjectReference(
            object reference,
            Type referenceType,
            GameObject target,
            string relativePath,
            string fieldName)
        {
            var setMethod = referenceType.GetMethods(BindingFlags.Public | BindingFlags.Instance)
                .FirstOrDefault(m => m.Name == "Set"
                    && m.GetParameters().Length == 1
                    && m.GetParameters()[0].ParameterType == typeof(GameObject));
            if (setMethod != null)
            {
                setMethod.Invoke(reference, new object[] { target });
                return;
            }

            // Fallback: set the public referencePath field directly.
            var refPathField = referenceType.GetField("referencePath", BindingFlags.Public | BindingFlags.Instance);
            if (refPathField != null)
            {
                refPathField.SetValue(reference, relativePath);
                return;
            }
            throw new InvalidOperationException(
                $"AvatarObjectReference field '{fieldName}' has no usable Set method or referencePath field.");
        }

        // Describe the same Json.NET conversion contract used by ConvertScalar.
        // References use our existing path converter rather than Unity object internals.
        private static readonly IContractResolver FieldContractResolver = new DefaultContractResolver();

        private static JObject DescribeWritableFields(Type componentType)
        {
            var fields = new JObject();
            const BindingFlags flags = BindingFlags.Instance | BindingFlags.Public | BindingFlags.DeclaredOnly;
            for (var type = componentType; type != null && type.Namespace != null
                && type.Namespace.StartsWith("nadena.dev.", StringComparison.Ordinal); type = type.BaseType)
            {
                foreach (var member in type.GetFields(flags).Cast<MemberInfo>()
                    .Concat(type.GetProperties(flags).Where(p => p.CanWrite && p.GetIndexParameters().Length == 0)))
                {
                    if (member is FieldInfo field && (field.IsInitOnly || field.IsLiteral)) continue;
                    if (fields[member.Name] == null)
                        fields[member.Name] = DescribeFieldInput(GetMemberType(member), new HashSet<Type>());
                }
            }
            return fields;
        }

        private static JObject DescribeFieldInput(Type type, HashSet<Type> visiting)
        {
            var schema = new JObject { ["clrType"] = type.FullName };
            if (type.Name == "AvatarObjectReference")
            {
                schema["type"] = "object";
                schema["properties"] = new JObject { ["referencePath"] = new JObject {
                    ["type"] = "string", ["description"] = "Exact scene hierarchy path or path relative to avatarPath." } };
                schema["required"] = new JArray("referencePath");
                return schema;
            }
            if (typeof(UnityEngine.Object).IsAssignableFrom(type))
            {
                schema["type"] = "string";
                schema["description"] = typeof(GameObject).IsAssignableFrom(type) || typeof(Component).IsAssignableFrom(type)
                    ? "Exact scene hierarchy path." : "Exact project asset path, e.g. Assets/Materials/Body.mat.";
                return schema;
            }
            if (type.IsEnum)
            {
                schema["type"] = "string";
                schema["enum"] = new JArray(Enum.GetNames(type));
                return schema;
            }
            var contract = FieldContractResolver.ResolveContract(type);
            if (contract is JsonPrimitiveContract || contract is JsonStringContract)
            {
                schema["type"] = type == typeof(bool) ? "boolean" : type == typeof(string) || type == typeof(char)
                    ? "string" : type == typeof(float) || type == typeof(double) || type == typeof(decimal) ? "number" : "integer";
                return schema;
            }
            if (!visiting.Add(type))
            {
                schema["description"] = "Recursive value of the indicated clrType.";
                return schema;
            }
            try
            {
                if (contract is JsonArrayContract array)
                {
                    schema["type"] = "array";
                    schema["items"] = DescribeFieldInput(array.CollectionItemType, visiting);
                }
                else if (contract is JsonObjectContract obj)
                {
                    schema["type"] = "object";
                    var properties = new JObject();
                    foreach (var property in obj.Properties.Where(p => p.Writable && !p.Ignored))
                        properties[property.PropertyName] = DescribeFieldInput(property.PropertyType, visiting);
                    schema["properties"] = properties;
                }
                return schema;
            }
            finally { visiting.Remove(type); }
        }

        // --- reflection helpers ------------------------------------------------------

        private static MemberInfo ResolveMember(Type type, string memberName)
        {
            const BindingFlags flags = BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic;
            var field = type.GetField(memberName, flags);
            if (field != null) { return field; }
            return type.GetProperty(memberName, flags);
        }

        private static Type GetMemberType(MemberInfo member)
        {
            return member is FieldInfo field ? field.FieldType : ((PropertyInfo)member).PropertyType;
        }

        private static bool CanWriteMember(MemberInfo member)
        {
            if (member is FieldInfo field) { return !field.IsInitOnly && !field.IsLiteral; }
            return member is PropertyInfo property && property.CanWrite;
        }

        private static object GetMemberValue(object source, MemberInfo member)
        {
            return member is FieldInfo field ? field.GetValue(source) : ((PropertyInfo)member).GetValue(source);
        }

        private static void SetMemberValue(object target, MemberInfo member, object value)
        {
            if (member is FieldInfo field) { field.SetValue(target, value); return; }
            var property = (PropertyInfo)member;
            if (property.CanWrite) { property.SetValue(target, value); }
        }

        // --- scene / type resolution -------------------------------------------------

        private static Transform ResolveAvatarRoot(string avatarPath)
        {
            if (string.IsNullOrWhiteSpace(avatarPath)) { return null; }
            var normalized = NormalizePath(avatarPath);
            var matches = new HashSet<Transform>();
            foreach (var rootTypeName in new[]
            {
                "VRC.SDK3.Avatars.Components.VRCAvatarDescriptor",
                "nadena.dev.ndmf.runtime.components.NDMFAvatarRoot"
            })
            {
                var rootType = FindType(rootTypeName);
                if (rootType == null) { continue; }
                foreach (var component in Resources.FindObjectsOfTypeAll(rootType)
                    .OfType<Component>()
                    .Where(IsSceneComponent)
                    .Where(component => NormalizePath(GetTransformPath(component.transform)) == normalized))
                {
                    matches.Add(component.transform);
                }
            }
            if (matches.Count > 1)
                throw new InvalidOperationException($"Avatar root path is ambiguous: '{avatarPath}'.");
            return matches.SingleOrDefault();
        }

        private static Transform FindAvatarRootFor(Transform t)
        {
            var current = t;
            while (current != null)
            {
                foreach (var rootTypeName in new[]
                {
                    "VRC.SDK3.Avatars.Components.VRCAvatarDescriptor",
                    "nadena.dev.ndmf.runtime.components.NDMFAvatarRoot"
                })
                {
                    var rootType = FindType(rootTypeName);
                    if (rootType != null && current.GetComponent(rootType) != null) { return current; }
                }
                current = current.parent;
            }
            return null;
        }

        private static GameObject ResolveSceneObject(string rawPath, Transform avatarRoot)
        {
            var path = NormalizePath(rawPath);
            if (string.IsNullOrEmpty(path)) { return null; }
            var candidates = Resources.FindObjectsOfTypeAll<Transform>()
                .Where(IsSceneComponent).ToList();
            if (avatarRoot != null)
            {
                var rootPath = NormalizePath(GetTransformPath(avatarRoot));
                var scopedPath = path == rootPath || path == avatarRoot.name
                    ? rootPath
                    : path.StartsWith(rootPath + "/", StringComparison.Ordinal)
                        ? path
                        : path.StartsWith(avatarRoot.name + "/", StringComparison.Ordinal)
                            ? rootPath + path.Substring(avatarRoot.name.Length)
                            : rootPath + "/" + path;
                var scoped = candidates.Where(t => (t == avatarRoot || t.IsChildOf(avatarRoot))
                    && NormalizePath(GetTransformPath(t)) == scopedPath).ToList();
                if (scoped.Count > 1)
                    throw new InvalidOperationException($"Scene object path is ambiguous: '{rawPath}'.");
                if (scoped.Count == 1) { return scoped[0].gameObject; }
            }
            var exact = candidates.Where(t => NormalizePath(GetTransformPath(t)) == path).ToList();
            if (exact.Count > 1)
                throw new InvalidOperationException($"Scene object path is ambiguous: '{rawPath}'.");
            if (exact.Count == 1) { return exact[0].gameObject; }
            // A qualified path must never degrade to an unrelated object's leaf name.
            if (path.Contains("/")) { return null; }
            var leaves = candidates.Where(t => t.name.Equals(path, StringComparison.Ordinal)).ToList();
            if (leaves.Count > 1)
                throw new InvalidOperationException($"Scene object name is ambiguous: '{rawPath}'.");
            return leaves.Count == 1 ? leaves[0].gameObject : null;
        }

        private static bool IsSceneComponent(Component component)
        {
            return component != null
                && component.gameObject != null
                && component.gameObject.scene.IsValid()
                && component.gameObject.scene.isLoaded
                && !EditorUtility.IsPersistent(component.gameObject);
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

        private static string NormalizePath(string value)
        {
            return (value ?? string.Empty).Replace("\\", "/").Trim('/');
        }

        private static Type FindType(string fullName)
        {
            return AppDomain.CurrentDomain.GetAssemblies()
                .Select(assembly =>
                {
                    try { return assembly.GetType(fullName, false); }
                    catch { return null; }
                })
                .FirstOrDefault(type => type != null);
        }

        private class AssignmentPlan
        {
            public MemberInfo member;
            public Type memberType;
            public string raw;       // for references
            public string fieldPath; // for nested structured-field references
            public JToken token;     // for scalar fields
            public ReferenceKind kind;
            public object resolvedValue;
            public object convertedValue;
            public string resolvedDisplay;
            public string avatarRelativePath;
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_inspect_modular_avatar_component",
        Summary = AvatarCommandDescriptions.InspectModularAvatarComponent,
        Access = VRCForgeCommandAccess.ReadOnly
    )]
    public static class MAComponentInspector
    {
        public const string ToolName = "vrc_inspect_modular_avatar_component";

        public class Parameters
        {
            [VRCForgeInput("Full hierarchy path of the scene object to inspect.", IsRequired = true)]
            public string gameObjectPath { get; set; } = "";
            [VRCForgeInput("Supported Modular Avatar alias or fully qualified nadena.dev component type.", IsRequired = true)]
            public string componentType { get; set; } = "";
            [VRCForgeInput("Optional avatar root path used to resolve the scene object.", IsRequired = false)]
            public string avatarPath { get; set; } = "";
        }

        public static object HandleCommand(JObject @params)
        {
            return MAComponentWriter.HandleInspectCommand(@params);
        }
    }
}
