using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.Animations;
using UnityEngine;
using VRCForge.Core.MCP;
using VRC.SDK3.Avatars.Components;
using VRC.SDK3.Avatars.ScriptableObjects;

namespace VRCForge.Editor
{
    // ------------------------------------------------------------------
    // Generic avatar authoring primitives (v0.5): expression parameters,
    // expression menus, and FX animator states. These are reusable building
    // blocks for wardrobe workflows and future avatar-editing skills.
    //
    // All writes support preview and register Undo. Payload keys avoid the
    // gateway auto-unwrap trap (data/result/payload/value at top level).
    // ------------------------------------------------------------------

    internal static class ExpressionWritePersistence
    {
        internal static Dictionary<string, JToken> Capture(UnityEngine.Object asset)
        {
            var result = new Dictionary<string, JToken>(StringComparer.OrdinalIgnoreCase);
            var pending = new Stack<UnityEngine.Object>();
            if (asset != null) pending.Push(asset);
            while (pending.Count > 0)
            {
                var current = pending.Pop();
                var path = AssetDatabase.GetAssetPath(current);
                if (string.IsNullOrWhiteSpace(path)) throw new InvalidOperationException("Expression asset has no persistent path.");
                if (result.ContainsKey(path)) continue;
                result[path] = JToken.Parse(EditorJsonUtility.ToJson(current));
                if (current is VRCExpressionsMenu menu)
                    foreach (var control in menu.controls ?? new List<VRCExpressionsMenu.Control>())
                        if (control?.subMenu != null) pending.Push(control.subMenu);
            }
            return result;
        }

        internal static void RequireCleanSceneForNewReference(VRCAvatarDescriptor descriptor, bool willAssign)
        {
            if (!willAssign) return;
            var scene = descriptor.gameObject.scene;
            if (!scene.IsValid() || !scene.isLoaded)
                throw new InvalidOperationException("Assigning a new expression reference requires a loaded scene before mutation.");
            using (var so = new SerializedObject(descriptor))
            {
                var menuProp = so.FindProperty("expressionsMenu");
                var paramProp = so.FindProperty("expressionParameters");
                if ((menuProp != null && menuProp.objectReferenceValue == null && menuProp.objectReferenceInstanceIDValue != 0)
                    || (paramProp != null && paramProp.objectReferenceValue == null && paramProp.objectReferenceInstanceIDValue != 0))
                {
                    throw new InvalidOperationException("New expression references require a valid serialized descriptor reference; broken/missing asset references will not be replaced.");
                }
            }
        }

        internal static JObject ReadDescriptorReference(string sceneText, ulong descriptorId, string field)
        {
            // Read exactly one native descriptor block, not another avatar's reference or
            // an inherited prefab value. Unsupported serialization fails before assignment.
            var blocks = System.Text.RegularExpressions.Regex.Matches(sceneText,
                @"(?m)^--- !u!114 &" + descriptorId.ToString(System.Globalization.CultureInfo.InvariantCulture)
                + @"\r?\n(?<body>[\s\S]*?)(?=^--- !u!|\z)");
            if (descriptorId == 0 || blocks.Count != 1)
                throw new InvalidOperationException("New expression references require an exact serialized scene descriptor block; prefab/inherited or non-text descriptors are not supported.");
            var references = System.Text.RegularExpressions.Regex.Matches(blocks[0].Groups["body"].Value,
                @"(?m)^  " + System.Text.RegularExpressions.Regex.Escape(field) + @": \{(?<reference>[^}]+)\}");
            if (references.Count != 1) throw new InvalidOperationException("Serialized expression reference is missing or ambiguous.");
            var reference = references[0].Groups["reference"].Value;
            var ids = System.Text.RegularExpressions.Regex.Matches(reference, @"\bfileID:\s*(-?[0-9]+)");
            var guids = System.Text.RegularExpressions.Regex.Matches(reference, @"\bguid:\s*([a-fA-F0-9]{32})\b");
            if (ids.Count != 1 || guids.Count > 1 || !long.TryParse(ids[0].Groups[1].Value,
                    System.Globalization.NumberStyles.Integer, System.Globalization.CultureInfo.InvariantCulture, out var fileId)
                || (fileId != 0 && guids.Count != 1))
                throw new InvalidOperationException("Serialized expression asset reference is invalid.");
            return new JObject { ["fileID"] = fileId, ["guid"] = guids.Count == 1 ? guids[0].Groups[1].Value : "" };
        }

        internal static object SaveAndVerify(Dictionary<string, JToken> before, UnityEngine.Object root,
            VRCAvatarDescriptor descriptor, bool assignedReference, bool isMenu,
            IEnumerable<string> plannedAssetPaths, UnityEngine.Object target = null)
        {
            if (plannedAssetPaths == null) throw new InvalidOperationException("Expression save requires an explicit asset write plan.");
            var writable = new HashSet<string>(plannedAssetPaths, StringComparer.OrdinalIgnoreCase);
            var rootPath = AssetDatabase.GetAssetPath(root);
            var targetPath = AssetDatabase.GetAssetPath(target ?? root);
            if (!writable.Contains(rootPath) || !writable.Contains(targetPath))
                throw new InvalidOperationException("Expression save target is outside the approved asset write plan.");
            var expected = Capture(root);
            // Reachability grants read access, not write ownership: a newly linked
            // existing submenu is not a newly created asset. Only planned paths
            // can be new writes; existing unexpected changes fail before any save.
            var changed = expected.Keys.Where(path => before.TryGetValue(path, out var old)
                ? !JToken.DeepEquals(old, expected[path]) : writable.Contains(path))
                .Concat(new[] { targetPath })
                .Distinct(StringComparer.OrdinalIgnoreCase).OrderBy(path => path, StringComparer.Ordinal).ToArray();
            if (changed.Any(path => !writable.Contains(path)))
                throw new InvalidOperationException("Expression asset changed outside the approved asset write plan.");
            var guids = changed.ToDictionary(path => path, path => AssetDatabase.AssetPathToGUID(path));
            foreach (var path in changed)
            {
                var asset = AssetDatabase.LoadAssetAtPath<UnityEngine.Object>(path)
                    ?? throw new InvalidOperationException("Expression asset disappeared before save: " + path);
                EditorUtility.SetDirty(asset);
                AssetDatabase.SaveAssetIfDirty(asset);
                if (EditorUtility.IsDirty(asset)) throw new InvalidOperationException("Expression asset remained dirty: " + path);
            }
            var readback = new List<object>();
            foreach (var path in changed)
            {
                AssetDatabase.ImportAsset(path, ImportAssetOptions.ForceSynchronousImport | ImportAssetOptions.ForceUpdate);
                var actual = AssetDatabase.LoadAssetAtPath<UnityEngine.Object>(path)
                    ?? throw new InvalidOperationException("Expression persisted asset missing: " + path);
                if (!JToken.DeepEquals(expected[path], JToken.Parse(EditorJsonUtility.ToJson(actual))))
                    throw new InvalidOperationException("Expression persisted state differs from expected: " + path);
                var evidence = SceneObjectCopyCore.ReadStableAssetEvidence(path, "expression persisted readback");
                if (evidence.Guid != guids[path]) throw new InvalidOperationException("Expression asset GUID changed: " + path);
                readback.Add(new { path, assetGuid = evidence.Guid, fileDigest = evidence.File.Digest, state = expected[path] });
            }
            object sceneReadback = null;
            if (assignedReference)
            {
                var scene = descriptor.gameObject.scene;
                var sceneGuid = string.IsNullOrEmpty(scene.path)
                    ? "untitled:" + scene.handle
                    : AssetDatabase.AssetPathToGUID(scene.path);
                var descriptorId = GlobalObjectId.GetGlobalObjectIdSlow(descriptor).targetObjectId;
                if (!AssetDatabase.TryGetGUIDAndLocalFileIdentifier(root, out string referenceGuid, out long referenceFileId))
                    throw new InvalidOperationException("Expression asset has no stable serialized reference.");
                var rootGuid = AssetDatabase.AssetPathToGUID(AssetDatabase.GetAssetPath(root));
                Undo.FlushUndoRecordObjects();
                UnityEditor.SceneManagement.EditorSceneManager.MarkSceneDirty(scene);
                var liveReference = isMenu ? (UnityEngine.Object)descriptor.expressionsMenu : (UnityEngine.Object)descriptor.expressionParameters;
                if (!ReferenceEquals(liveReference, root))
                    throw new InvalidOperationException("In-memory expression descriptor reference differs.");
                sceneReadback = new { path = scene.path, assetGuid = sceneGuid, inMemory = true, sceneSaved = false, referenceGuid = rootGuid, referenceFileId, descriptorFileId = descriptorId };
            }
            var affectedPaths = changed.ToArray();
            return new { persisted = !assignedReference, inMemory = assignedReference, assets = readback.ToArray(), scene = sceneReadback, changedAssetCount = changed.Length,
                affected = new { count = affectedPaths.Length, items = affectedPaths.Take(20).ToArray(), handle = AssetDatabase.AssetPathToGUID(AssetDatabase.GetAssetPath(root)) } };
        }
    }

    internal static class AvatarAuthoringCrudCore
    {
        internal static VRCAvatarDescriptor ResolveAvatarDescriptor(string avatarPath)
        {
            var descriptors = Resources.FindObjectsOfTypeAll<VRCAvatarDescriptor>()
                .Where(item => item != null && item.gameObject.scene.IsValid() && item.gameObject.scene.isLoaded && !EditorUtility.IsPersistent(item))
                .OrderBy(item => item.name)
                .ToList();
            if (descriptors.Count == 0)
            {
                throw new InvalidOperationException("No scene VRChat avatar descriptor was found.");
            }

            var normalized = ComponentCrudCore.NormalizePath(avatarPath);
            var matches = string.IsNullOrEmpty(normalized)
                ? descriptors
                : descriptors.Where(item => ComponentCrudCore.NormalizePath(GetTransformPath(item.transform)) == normalized).ToList();
            if (matches.Count == 0 && !normalized.Contains("/"))
                matches = descriptors.Where(item => item.name.Equals(avatarPath, StringComparison.OrdinalIgnoreCase)).ToList();
            if (matches.Count != 1)
                throw new InvalidOperationException(matches.Count > 1
                    ? $"Avatar descriptor is ambiguous: {avatarPath}. Provide an exact unique hierarchy path."
                    : $"Avatar descriptor not found: {avatarPath}");
            return matches[0];
        }

        internal static VRCExpressionParameters.ValueType ParseExpressionParameterType(string value)
        {
            if (Enum.TryParse(value, true, out VRCExpressionParameters.ValueType parsed))
            {
                return parsed;
            }
            return VRCExpressionParameters.ValueType.Int;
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

        internal static string GetTransformPath(Transform transform)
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

        internal static string NormalizePath(string value)
        {
            return (value ?? string.Empty).Replace("\\", "/").Trim().Trim('/');
        }

        internal static string NormalizeAssetDir(string value, string avatarName, string category)
        {
            return GeneratedAssetPaths.ResolveDirectory(value, avatarName, category, categorizeExplicit: true);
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

        internal static string Sanitize(string value, string fallback)
        {
            var cleaned = new string((value ?? string.Empty).Select(c => char.IsLetterOrDigit(c) || c == '_' ? c : '_').ToArray()).Trim('_');
            return string.IsNullOrWhiteSpace(cleaned) ? fallback : cleaned;
        }

        internal static void EnsureAssetFolder(string assetPath)
        {
            var normalized = GeneratedAssetPaths.ValidateNewAssetPath(assetPath);
            var parts = normalized.Split('/');
            if (parts.Length == 0 || parts[0] != "Assets")
            {
                throw new InvalidOperationException($"Generated asset folder must be under Assets: {assetPath}");
            }

            var current = "Assets";
            for (var index = 1; index < parts.Length; index++)
            {
                var next = $"{current}/{parts[index]}";
                if (!AssetDatabase.IsValidFolder(next))
                {
                    AssetDatabase.CreateFolder(current, parts[index]);
                }
                current = next;
            }
        }

        internal static VRCExpressionParameters EnsureExpressionParametersAsset(VRCAvatarDescriptor descriptor, string assetDir, string plannedPath = null)
        {
            if (descriptor.expressionParameters != null)
            {
                return descriptor.expressionParameters;
            }

            EnsureAssetFolder(assetDir);
            var asset = ScriptableObject.CreateInstance<VRCExpressionParameters>();
            asset.parameters = Array.Empty<VRCExpressionParameters.Parameter>();
            var path = string.IsNullOrWhiteSpace(plannedPath) ? GeneratedAssetPaths.UniqueAssetPath($"{assetDir}/{Sanitize(descriptor.name, "Avatar")}_ExpressionParameters.asset") : GeneratedAssetPaths.ValidateNewAssetPath(plannedPath);
            AssetDatabase.CreateAsset(asset, path);
            Undo.RegisterCreatedObjectUndo(asset, "Create expression parameters asset");
            descriptor.expressionParameters = asset;
            EditorUtility.SetDirty(descriptor);
            return asset;
        }

        internal static VRCExpressionsMenu EnsureRootMenuAsset(VRCAvatarDescriptor descriptor, string assetDir, string plannedPath = null)
        {
            if (descriptor.expressionsMenu != null)
            {
                return descriptor.expressionsMenu;
            }

            EnsureAssetFolder(assetDir);
            var asset = ScriptableObject.CreateInstance<VRCExpressionsMenu>();
            asset.controls = new List<VRCExpressionsMenu.Control>();
            var path = string.IsNullOrWhiteSpace(plannedPath) ? GeneratedAssetPaths.UniqueAssetPath($"{assetDir}/{Sanitize(descriptor.name, "Avatar")}_ExpressionsMenu.asset") : GeneratedAssetPaths.ValidateNewAssetPath(plannedPath);
            AssetDatabase.CreateAsset(asset, path);
            Undo.RegisterCreatedObjectUndo(asset, "Create expressions menu asset");
            descriptor.expressionsMenu = asset;
            EditorUtility.SetDirty(descriptor);
            return asset;
        }

        internal static void EnsureNoBrokenFxReference(VRCAvatarDescriptor descriptor)
        {
            using (var so = new SerializedObject(descriptor))
            {
                var layers = so.FindProperty("baseAnimationLayers");
                if (layers == null || !layers.isArray) return;
                for (var i = 0; i < layers.arraySize; i++)
                {
                    var elem = layers.GetArrayElementAtIndex(i);
                    var typeProp = elem.FindPropertyRelative("type");
                    var animProp = elem.FindPropertyRelative("animatorController");
                    if (typeProp != null
                        && typeProp.intValue == (int)VRCAvatarDescriptor.AnimLayerType.FX
                        && animProp != null
                        && animProp.objectReferenceValue == null
                        && animProp.objectReferenceInstanceIDValue != 0)
                    {
                        throw new InvalidOperationException("An existing serialized FX reference could not be resolved; it will not be replaced.");
                    }
                }
            }
        }

        internal static AnimatorController EnsureFxController(VRCAvatarDescriptor descriptor, string assetDir, string plannedPath = null)
        {
            var existing = GetFxController(descriptor);
            if (existing != null)
            {
                return existing;
            }

            var scene = descriptor.gameObject.scene;
            if (!scene.IsValid() || !scene.isLoaded)
                throw new InvalidOperationException("Assigning a new FX controller requires a loaded Avatar scene.");
            EnsureNoBrokenFxReference(descriptor);
            EnsureAssetFolder(assetDir);
            var path = string.IsNullOrWhiteSpace(plannedPath) ? GeneratedAssetPaths.UniqueAssetPath($"{assetDir}/{Sanitize(descriptor.name, "Avatar")}_FX.controller") : GeneratedAssetPaths.ValidateNewAssetPath(plannedPath);
            var controller = AnimatorController.CreateAnimatorControllerAtPath(path);
            Undo.RegisterCreatedObjectUndo(controller, "Create FX animator controller");
            var layers = descriptor.baseAnimationLayers?.ToList() ?? new List<VRCAvatarDescriptor.CustomAnimLayer>();
            var index = layers.FindIndex(layer => layer.type == VRCAvatarDescriptor.AnimLayerType.FX);
            if (index < 0)
            {
                layers.Add(new VRCAvatarDescriptor.CustomAnimLayer
                {
                    type = VRCAvatarDescriptor.AnimLayerType.FX,
                    isDefault = false,
                    animatorController = controller
                });
            }
            else
            {
                var layer = layers[index];
                layer.isDefault = false;
                layer.animatorController = controller;
                layers[index] = layer;
            }
            descriptor.baseAnimationLayers = layers.ToArray();
            EditorUtility.SetDirty(descriptor);
            return controller;
        }

        internal static AnimatorController GetFxController(VRCAvatarDescriptor descriptor)
        {
            var slots = (descriptor.baseAnimationLayers ?? Array.Empty<VRCAvatarDescriptor.CustomAnimLayer>())
                .Where(layer => layer.type == VRCAvatarDescriptor.AnimLayerType.FX).ToArray();
            if (slots.Length > 1) throw new InvalidOperationException("Avatar FX layer is ambiguous; resolve duplicate FX slots before editing.");
            if (slots.Length == 0 || slots[0].animatorController == null) return null;
            if (!(slots[0].animatorController is AnimatorController controller))
                throw new InvalidOperationException("The FX slot contains an unsupported runtime controller; it will not be replaced.");
            return controller;
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_ensure_expression_parameter",
        PreviewMode = VRCForgePreviewMode.Explicit,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Create or update an avatar VRCExpressionParameters entry (Bool/Int/Float), creating the parameters asset if missing. Supports preview."
    )]
    public static class EnsureExpressionParameterTool
    {
        public class Parameters
        {
            [VRCForgeInput("Avatar hierarchy path.", IsRequired = false)] public string avatarPath { get; set; } = "";
            [VRCForgeInput("Expression parameter name.", IsRequired = true)] public string parameterName { get; set; } = "";
            [VRCForgeInput("Expression parameter value type.", IsRequired = false)] public string valueType { get; set; } = "Int";
            [VRCForgeInput("Default parameter value.", IsRequired = false)] public float? defaultValue { get; set; } = 0f;
            [VRCForgeInput("Persist the parameter in avatar data.", IsRequired = false)] public bool? saved { get; set; } = true;
            [VRCForgeInput("Synchronize the parameter over the network.", IsRequired = false)] public bool? networkSynced { get; set; } = true;
            [VRCForgeInput("Return a non-mutating preview.", IsRequired = false)] public bool? preview { get; set; } = false;
            [VRCForgeInput("Asset directory for a newly created expression-parameters asset.", IsRequired = false)] public string assetDir { get; set; } = "";
            [VRCForgeInput("Exact checkpointAssetPaths returned by the approved preview.", IsRequired = false)] public string[] expectedCheckpointAssetPaths { get; set; } = Array.Empty<string>();
        }

        public static object HandleCommand(JObject @params)
        {
            var mutationStarted = false;
            var recovery = new WriteAnimationCurveTool.AssetEditRecovery();
            var receipts = new List<TransactionReceipt>();
            var transactionHandle = "";
            try
            {
                @params = @params ?? new JObject();
                var avatarPath = @params["avatarPath"]?.ToString() ?? "";
                var parameterName = (@params["parameterName"]?.ToString() ?? "").Trim();
                var type = AvatarAuthoringCrudCore.ParseExpressionParameterType(@params["valueType"]?.ToString() ?? "Int");
                var defaultValue = @params["defaultValue"]?.Value<float?>() ?? 0f;
                var saved = @params["saved"]?.Value<bool?>() ?? true;
                var networkSynced = @params["networkSynced"]?.Value<bool?>() ?? true;
                var preview = @params["preview"]?.Value<bool?>() ?? false;
                var expectedCheckpointAssetPaths = @params["expectedCheckpointAssetPaths"]?.ToObject<string[]>();
                if (string.IsNullOrWhiteSpace(parameterName))
                {
                    return VRCForgeToolResult.Failed("parameterName is required.");
                }

                var descriptor = AvatarAuthoringCrudCore.ResolveAvatarDescriptor(avatarPath);
                var assetDir = AvatarAuthoringCrudCore.NormalizeAssetDir(@params["assetDir"]?.ToString(), descriptor.name, GeneratedAssetPaths.Parameters);
                var asset = descriptor.expressionParameters;
                var assetPath = asset != null ? AssetDatabase.GetAssetPath(asset)
                    : GeneratedAssetPaths.UniqueAssetPath($"{assetDir}/{AvatarAuthoringCrudCore.Sanitize(descriptor.name, "Avatar")}_ExpressionParameters.asset");
                var matchingParameters = (asset?.parameters ?? Array.Empty<VRCExpressionParameters.Parameter>())
                    .Where(parameter => parameter != null && parameter.name == parameterName).ToArray();
                if (matchingParameters.Length > 1) throw new InvalidOperationException("Expression parameter name is ambiguous: " + parameterName);
                var existing = matchingParameters.FirstOrDefault();
                var plan = new
                {
                    action = "ensure_expression_parameter",
                    avatarPath = AvatarAuthoringCrudCore.GetTransformPath(descriptor.transform),
                    avatarName = descriptor.name,
                    parameterName,
                    valueType = type.ToString(),
                    defaultValue,
                    saved,
                    networkSynced,
                    willCreateAsset = asset == null,
                    willCreateParameter = existing == null,
                    existingValueType = existing != null ? existing.valueType.ToString() : null,
                    assetDir,
                    assetPath,
                    checkpointAssetPaths = AvatarAuthoringCrudCore.CheckpointAssetPaths(
                        new[] { assetPath, asset == null ? descriptor.gameObject.scene.path : null })
                };
                if (preview)
                {
                    return VRCForgeToolResult.Completed($"Preview: would ensure expression parameter '{parameterName}'.", new { ok = true, preview = true, plan });
                }
                AvatarAuthoringCrudCore.RequireExpectedCheckpointAssetPaths(
                    plan.checkpointAssetPaths, expectedCheckpointAssetPaths);

                var assetWasMissing = asset == null;
                ExpressionWritePersistence.RequireCleanSceneForNewReference(descriptor, assetWasMissing);
                if (asset != null && EditorUtility.IsDirty(asset))
                    throw new InvalidOperationException("Save existing expression parameter edits before this operation.");
                var persistenceBefore = ExpressionWritePersistence.Capture(asset);
                recovery.Capture(assetPath);
                var assetReceipt = new TransactionReceipt
                {
                    Asset = asset != null ? AssetDatabase.GetAssetPath(asset) : "expression_parameters",
                    Before = DescribeParameter(existing)
                };
                receipts.Add(assetReceipt);
                TransactionReceipt descriptorReceipt = null;
                if (assetWasMissing)
                {
                    descriptorReceipt = new TransactionReceipt
                    {
                        Asset = "avatar_descriptor.expressionParameters",
                        Before = new { assetPath = "" }
                    };
                    receipts.Add(descriptorReceipt);
                }
                recovery.Begin();
                if (assetWasMissing) Undo.RegisterCompleteObjectUndo(descriptor, "Assign expression parameters");
                mutationStarted = true;
                asset = AvatarAuthoringCrudCore.EnsureExpressionParametersAsset(descriptor, assetDir, assetPath);
                assetPath = AssetDatabase.GetAssetPath(asset);
                transactionHandle = assetPath;
                assetReceipt.Asset = assetPath;
                if (descriptorReceipt != null)
                {
                    descriptorReceipt.After = new { assetPath = AssetDatabase.GetAssetPath(descriptor.expressionParameters) };
                    descriptorReceipt.Status = "succeeded";
                }
                var parameters = asset.parameters?.Where(parameter => parameter != null).ToList() ?? new List<VRCExpressionParameters.Parameter>();
                var index = parameters.FindIndex(parameter => parameter.name == parameterName);
                Undo.RegisterCompleteObjectUndo(asset, "Ensure expression parameter");
                var created = index < 0;
                var item = created
                    ? new VRCExpressionParameters.Parameter { name = parameterName }
                    : parameters[index];
                item.valueType = type;
                item.defaultValue = defaultValue;
                item.saved = saved;
                item.networkSynced = networkSynced;
                if (created)
                {
                    parameters.Add(item);
                }
                else
                {
                    parameters[index] = item;
                }
                asset.parameters = parameters.ToArray();
                EditorUtility.SetDirty(asset);
                var persistedReadback = ExpressionWritePersistence.SaveAndVerify(persistenceBefore, asset, descriptor, assetWasMissing, false, plan.checkpointAssetPaths);
                var readbackAsset = AssetDatabase.LoadAssetAtPath<VRCExpressionParameters>(assetPath);
                if (readbackAsset == null)
                {
                    throw new InvalidOperationException($"Expression parameter asset readback failed: {assetPath}");
                }
                var readbackParameter = readbackAsset.parameters?.FirstOrDefault(parameter => parameter != null && parameter.name == parameterName);
                assetReceipt.After = DescribeParameter(readbackParameter);
                assetReceipt.Status = "succeeded";
                recovery.Complete();
                var paramMessage = assetWasMissing
                    ? $"Ensured expression parameter '{parameterName}'（{SceneObjectCopyCore.SceneNotSavedNotice}）."
                    : $"Ensured expression parameter '{parameterName}'.";
                return VRCForgeToolResult.Completed(paramMessage, new
                {
                    ok = true,
                    preview = false,
                    schema = "vrcforge.expression_write.v1",
                    verified = true,
                    sceneSaved = false,
                    inMemoryReadback = assetWasMissing,
                    readbackVerified = true,
                    persistedReadback = !assetWasMissing,
                    persistenceState = assetWasMissing ? "in_memory" : "persisted",
                    sceneSaveNotice = assetWasMissing ? SceneObjectCopyCore.SceneNotSavedNotice : string.Empty,
                    committed = true, commitState = "committed", mutationStarted = true, mutationApplied = true,
                    readback = persistedReadback,
                    affected = JObject.FromObject(persistedReadback)["affected"],
                    action = "ensure_expression_parameter",
                    parameterName,
                    valueType = type.ToString(),
                    parameterCreated = created,
                    assetPath,
                    transaction = BuildTransaction(receipts, transactionHandle)
                });
            }
            catch (Exception ex)
            {
                var restored = mutationStarted && recovery.Restore();
                if (restored) foreach (var receipt in receipts) receipt.RolledBack = true;
                var failed = receipts.FirstOrDefault(item => item.Status == "not_attempted");
                if (failed != null)
                {
                    failed.Status = "failed";
                    failed.Error = ex.Message;
                }
                return VRCForgeToolResult.FailedWithException($"Ensure expression parameter failed: {ex.Message}\n{ex.StackTrace}",
                    ex,
                    new
                    {
                        schema = "vrcforge.expression_write.v1", verified = false, mutationStarted,
                        committed = false, restored,
                        commitState = !mutationStarted ? "not_started" : restored ? "rolled_back" : "unknown",
                        checkpointRecoveryRequired = mutationStarted && !restored,
                        transaction = BuildTransaction(receipts, transactionHandle)
                    });
            }
        }

        private static object DescribeParameter(VRCExpressionParameters.Parameter parameter)
        {
            return parameter == null
                ? (object)new { exists = false }
                : new
                {
                    exists = true,
                    parameter.name,
                    valueType = parameter.valueType.ToString(),
                    parameter.defaultValue,
                    parameter.saved,
                    parameter.networkSynced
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

        private sealed class TransactionReceipt
        {
            public string Asset = "";
            public object Before;
            public object After;
            public string Status = "not_attempted";
            public string Error = "";
            public bool RolledBack = false;
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_ensure_expression_menu_control",
        PreviewMode = VRCForgePreviewMode.Explicit,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Create an avatar expression menu control under a menu path, creating root/submenus when needed. Supports Toggle/SubMenu and preview."
    )]
    public static class EnsureExpressionMenuControlTool
    {
        public class Parameters
        {
            [VRCForgeInput("Avatar hierarchy path.", IsRequired = false)] public string avatarPath { get; set; } = "";
            [VRCForgeInput("Submenu control-name hierarchy from the Avatar root expression menu, e.g. Clothing/Casual; empty means root. Not an Assets/... asset path.", IsRequired = false)] public string menuPath { get; set; } = "";
            [VRCForgeInput("Display name for the control.", IsRequired = false)] public string controlName { get; set; } = "Control";
            [VRCForgeInput("Expression menu control type.", IsRequired = false)] public string controlType { get; set; } = "Toggle";
            [VRCForgeInput("Bound expression parameter name.", IsRequired = true)] public string parameterName { get; set; } = "";
            [VRCForgeInput("Control parameter value.", IsRequired = false)] public float? controlValue { get; set; } = 0f;
            [VRCForgeInput("Return a non-mutating preview.", IsRequired = false)] public bool? preview { get; set; } = false;
            [VRCForgeInput("Asset directory for a newly created expression menu.", IsRequired = false)] public string assetDir { get; set; } = "";
            [VRCForgeInput("Exact checkpointAssetPaths returned by the approved preview.", IsRequired = false)] public string[] expectedCheckpointAssetPaths { get; set; } = Array.Empty<string>();
        }

        public static object HandleCommand(JObject @params)
        {
            var mutationStarted = false;
            var recovery = new WriteAnimationCurveTool.AssetEditRecovery();
            var beforeGraph = new Dictionary<string, JToken>(StringComparer.OrdinalIgnoreCase);
            VRCExpressionsMenu trackedRoot = null;
            var rootWasMissing = false;
            var transactionHandle = "";
            try
            {
                @params = @params ?? new JObject();
                var avatarPath = @params["avatarPath"]?.ToString() ?? "";
                var menuPath = AvatarAuthoringCrudCore.NormalizePath(@params["menuPath"]?.ToString() ?? "");
                var controlName = (@params["controlName"]?.ToString() ?? "Control").Trim();
                var controlTypeText = (@params["controlType"]?.ToString() ?? "Toggle").Trim();
                var parameterName = (@params["parameterName"]?.ToString() ?? "").Trim();
                var controlValue = @params["controlValue"]?.Value<float?>() ?? 0f;
                var preview = @params["preview"]?.Value<bool?>() ?? false;
                var expectedCheckpointAssetPaths = @params["expectedCheckpointAssetPaths"]?.ToObject<string[]>();
                if (string.IsNullOrWhiteSpace(controlName))
                {
                    return VRCForgeToolResult.Failed("controlName is required.");
                }

                var descriptor = AvatarAuthoringCrudCore.ResolveAvatarDescriptor(avatarPath);
                var assetDir = AvatarAuthoringCrudCore.NormalizeAssetDir(@params["assetDir"]?.ToString(), descriptor.name, GeneratedAssetPaths.Menus);
                var root = descriptor.expressionsMenu;
                var rootMenuAssetPath = root != null ? AssetDatabase.GetAssetPath(root)
                    : GeneratedAssetPaths.UniqueAssetPath($"{assetDir}/{AvatarAuthoringCrudCore.Sanitize(descriptor.name, "Avatar")}_ExpressionsMenu.asset");
                var type = ParseMenuControlType(controlTypeText);
                var exists = MenuContainsControl(root, menuPath, controlName, parameterName, Mathf.RoundToInt(controlValue), new HashSet<int>(), 0);
                var newMenuAssetPaths = PlanMenuAssetPaths(root, menuPath, assetDir, rootMenuAssetPath, controlName, type, exists);
                var checkpointAssetPaths = AvatarAuthoringCrudCore.CheckpointAssetPaths(
                    ExpressionWritePersistence.Capture(root).Keys
                        .Concat(new[] { rootMenuAssetPath })
                        .Concat(newMenuAssetPaths)
                        .Concat(root == null ? new[] { descriptor.gameObject.scene.path } : Array.Empty<string>()));
                var plan = new
                {
                    action = "ensure_expression_menu_control",
                    avatarPath = AvatarAuthoringCrudCore.GetTransformPath(descriptor.transform),
                    avatarName = descriptor.name,
                    menuPath,
                    controlName,
                    controlType = type.ToString(),
                    parameterName,
                    controlValue,
                    willCreateRootMenu = root == null,
                    willCreateControl = !exists,
                    assetDir,
                    rootMenuAssetPath,
                    newMenuAssetPaths,
                    checkpointAssetPaths
                };
                if (preview)
                {
                    return VRCForgeToolResult.Completed($"Preview: would ensure menu control '{controlName}'.", new { ok = true, preview = true, plan });
                }
                AvatarAuthoringCrudCore.RequireExpectedCheckpointAssetPaths(
                    checkpointAssetPaths, expectedCheckpointAssetPaths);

                rootWasMissing = root == null;
                ExpressionWritePersistence.RequireCleanSceneForNewReference(descriptor, rootWasMissing);
                var persistenceBefore = ExpressionWritePersistence.Capture(root);
                beforeGraph = CaptureMenuGraph(root);
                foreach (var path in persistenceBefore.Keys)
                {
                    var menu = AssetDatabase.LoadAssetAtPath<VRCExpressionsMenu>(path);
                    if (menu == null || EditorUtility.IsDirty(menu))
                        throw new InvalidOperationException("Save existing expression menu edits before this operation.");
                    recovery.Capture(path);
                }
                if (rootWasMissing) recovery.Capture(rootMenuAssetPath);
                foreach (var path in newMenuAssetPaths) recovery.Capture(path);
                recovery.Begin();
                if (rootWasMissing) Undo.RegisterCompleteObjectUndo(descriptor, "Assign expression menu");
                foreach (var path in persistenceBefore.Keys)
                    Undo.RegisterCompleteObjectUndo(AssetDatabase.LoadAssetAtPath<VRCExpressionsMenu>(path), "Ensure expression menu");
                mutationStarted = true;
                root = AvatarAuthoringCrudCore.EnsureRootMenuAsset(descriptor, assetDir, rootMenuAssetPath);
                trackedRoot = root;
                transactionHandle = AssetDatabase.GetAssetPath(root);
                var plannedMenuPaths = new Queue<string>(newMenuAssetPaths);
                var target = EnsureMenuPath(root, menuPath, assetDir, plannedMenuPaths);
                Undo.RegisterCompleteObjectUndo(target, "Ensure expression menu control");
                var created = false;
                var control = FindControlByName(target, controlName);
                if (control == null)
                {
                    target = EnsureMenuHasRoom(target, assetDir, plannedMenuPaths);
                    Undo.RegisterCompleteObjectUndo(target, "Ensure expression menu control");
                    control = new VRCExpressionsMenu.Control { name = controlName };
                    target.controls.Add(control);
                    created = true;
                }
                UpdateControl(control, type, parameterName, controlValue);
                if (type == VRCExpressionsMenu.Control.ControlType.SubMenu && control.subMenu == null)
                {
                    var subMenu = ScriptableObject.CreateInstance<VRCExpressionsMenu>();
                    subMenu.controls = new List<VRCExpressionsMenu.Control>();
                    var subPath = plannedMenuPaths.Dequeue();
                    AvatarAuthoringCrudCore.EnsureAssetFolder(assetDir);
                    AssetDatabase.CreateAsset(subMenu, subPath);
                    Undo.RegisterCreatedObjectUndo(subMenu, "Create submenu asset");
                    control.subMenu = subMenu;
                }
                EditorUtility.SetDirty(root);
                EditorUtility.SetDirty(target);
                var persistedReadback = ExpressionWritePersistence.SaveAndVerify(persistenceBefore, root, descriptor, rootWasMissing, true, checkpointAssetPaths, target);
                var readbackRoot = AssetDatabase.LoadAssetAtPath<VRCExpressionsMenu>(transactionHandle);
                if (readbackRoot == null)
                {
                    throw new InvalidOperationException($"Expression menu readback failed: {transactionHandle}");
                }
                var transaction = BuildMenuTransaction(
                    beforeGraph,
                    CaptureMenuGraph(readbackRoot),
                    transactionHandle,
                    rootWasMissing,
                    null);
                recovery.Complete();
                var menuMessage = rootWasMissing
                    ? $"Ensured menu control '{controlName}'（{SceneObjectCopyCore.SceneNotSavedNotice}）."
                    : $"Ensured menu control '{controlName}'.";
                return VRCForgeToolResult.Completed(menuMessage, new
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
                    affected = JObject.FromObject(persistedReadback)["affected"],
                    action = "ensure_expression_menu_control",
                    menuPath,
                    controlName,
                    controlType = type.ToString(),
                    parameterName,
                    controlFloat = controlValue,
                    controlCreated = created,
                    rootMenuPath = transactionHandle,
                    transaction
                });
            }
            catch (Exception ex)
            {
                var restored = mutationStarted && recovery.Restore();
                var failedGraph = beforeGraph;
                var failureReadbackComplete = restored || !mutationStarted;
                if (mutationStarted && !restored)
                {
                    try { failedGraph = CaptureMenuGraph(trackedRoot); failureReadbackComplete = true; }
                    catch { /* Preserve the original failure when a damaged menu cannot be inspected. */ }
                }
                return VRCForgeToolResult.FailedWithException($"Ensure expression menu control failed: {ex.Message}\n{ex.StackTrace}",
                    ex,
                    new
                    {
                        schema = "vrcforge.expression_write.v1", verified = false, mutationStarted, committed = false, restored,
                        commitState = !mutationStarted ? "not_started" : restored ? "rolled_back" : "unknown",
                        checkpointRecoveryRequired = mutationStarted && !restored, failureReadbackComplete,
                        transaction = BuildMenuTransaction(
                            beforeGraph,
                            failedGraph,
                            transactionHandle,
                            rootWasMissing && mutationStarted && !restored,
                            ex.Message)
                    });
            }
        }

        private static Dictionary<string, JToken> CaptureMenuGraph(VRCExpressionsMenu root)
        {
            var graph = new Dictionary<string, JToken>(StringComparer.OrdinalIgnoreCase);
            var visited = new HashSet<int>();
            var pending = new Stack<VRCExpressionsMenu>();
            if (root != null) pending.Push(root);
            while (pending.Count > 0)
            {
                var menu = pending.Pop();
                if (menu == null || !visited.Add(menu.GetInstanceID())) continue;
                var path = AssetDatabase.GetAssetPath(menu);
                if (string.IsNullOrWhiteSpace(path)) path = $"instance:{menu.GetInstanceID()}";
                graph[path] = new JObject
                {
                    ["exists"] = true,
                    ["value"] = JToken.Parse(EditorJsonUtility.ToJson(menu))
                };
                foreach (var control in menu.controls ?? new List<VRCExpressionsMenu.Control>())
                {
                    if (control?.subMenu != null) pending.Push(control.subMenu);
                }
            }
            return graph;
        }

        private static object BuildMenuTransaction(
            Dictionary<string, JToken> beforeGraph,
            Dictionary<string, JToken> afterGraph,
            string transactionHandle,
            bool rootWasMissing,
            string failure)
        {
            var missing = new JObject { ["exists"] = false };
            var transactionItems = beforeGraph.Keys
                .Union(afterGraph.Keys, StringComparer.OrdinalIgnoreCase)
                .Select(path => new
                {
                    path,
                    before = beforeGraph.TryGetValue(path, out var before) ? before : missing,
                    after = afterGraph.TryGetValue(path, out var after) ? after : missing
                })
                .Where(item => !JToken.DeepEquals(item.before, item.after))
                .Select(item => (object)new
                {
                    asset = item.path,
                    item.before,
                    item.after,
                    status = failure == null ? "succeeded" : "failed",
                    error = failure ?? "",
                    rolled_back = false
                })
                .ToList();
            if (rootWasMissing)
            {
                transactionItems.Insert(0, new
                {
                    asset = "avatar_descriptor.expressionsMenu",
                    before = (JToken)missing,
                    after = string.IsNullOrWhiteSpace(transactionHandle)
                        ? missing
                        : new JObject { ["exists"] = true, ["assetPath"] = transactionHandle },
                    status = failure == null ? "succeeded" : "failed",
                    error = failure ?? "",
                    rolled_back = false
                });
            }
            return new
            {
                assets_touched = transactionItems.Count,
                items = transactionItems.Take(20).ToArray(),
                handle = transactionHandle
            };
        }

        private static VRCExpressionsMenu.Control.ControlType ParseMenuControlType(string value)
        {
            if (Enum.TryParse(value, true, out VRCExpressionsMenu.Control.ControlType parsed))
            {
                return parsed;
            }
            return VRCExpressionsMenu.Control.ControlType.Toggle;
        }

        private static List<string> PlanMenuAssetPaths(VRCExpressionsMenu root, string menuPath, string assetDir,
            string rootMenuAssetPath, string controlName, VRCExpressionsMenu.Control.ControlType type, bool controlExists)
        {
            var reserved = new List<string> { rootMenuAssetPath };
            var current = root;
            foreach (var rawPart in menuPath.Split(new[] { '/' }, StringSplitOptions.RemoveEmptyEntries))
            {
                var part = rawPart.Trim();
                if (string.IsNullOrWhiteSpace(part)) continue;
                var existing = (current?.controls ?? new List<VRCExpressionsMenu.Control>()).SingleOrDefault(item => item != null && item.name == part && item.type == VRCExpressionsMenu.Control.ControlType.SubMenu && item.subMenu != null);
                if (existing != null)
                {
                    current = existing.subMenu;
                    continue;
                }
                PlanMenuRoom(current, assetDir, reserved);
                GeneratedAssetPaths.ReserveAssetPath($"{assetDir}/{AvatarAuthoringCrudCore.Sanitize(part, "Menu")}_SubMenu.asset", reserved, GeneratedAssetPaths.UniqueAssetPath);
                current = null;
            }
            if (!controlExists) PlanMenuRoom(current, assetDir, reserved);
            if (type == VRCExpressionsMenu.Control.ControlType.SubMenu
                && (!controlExists || FindControlByName(current, controlName)?.subMenu == null))
                GeneratedAssetPaths.ReserveAssetPath($"{assetDir}/{AvatarAuthoringCrudCore.Sanitize(controlName, "Menu")}_SubMenu.asset", reserved, GeneratedAssetPaths.UniqueAssetPath);
            return reserved.Skip(1).ToList();
        }

        private static void PlanMenuRoom(VRCExpressionsMenu menu, string assetDir, List<string> reserved, HashSet<int> visited = null)
        {
            if ((menu?.controls?.Count ?? 0) < VRCExpressionsMenu.MAX_CONTROLS) return;
            visited = visited ?? new HashSet<int>();
            if (!visited.Add(menu.GetInstanceID())) throw new InvalidOperationException("Expression menu overflow contains a cycle.");
            var overflow = (menu?.controls ?? new List<VRCExpressionsMenu.Control>()).SingleOrDefault(item => item != null && item.name == "More" && item.type == VRCExpressionsMenu.Control.ControlType.SubMenu && item.subMenu != null);
            if (overflow != null)
                PlanMenuRoom(overflow.subMenu, assetDir, reserved, visited);
            else
                GeneratedAssetPaths.ReserveAssetPath($"{assetDir}/Overflow_SubMenu.asset", reserved, GeneratedAssetPaths.UniqueAssetPath);
        }

        private static VRCExpressionsMenu EnsureMenuPath(VRCExpressionsMenu root, string menuPath, string assetDir, Queue<string> plannedMenuPaths)
        {
            if (root.controls == null)
            {
                root.controls = new List<VRCExpressionsMenu.Control>();
            }
            var current = root;
            foreach (var rawPart in menuPath.Split(new[] { '/' }, StringSplitOptions.RemoveEmptyEntries))
            {
                var part = rawPart.Trim();
                if (string.IsNullOrWhiteSpace(part))
                {
                    continue;
                }
                var existing = (current?.controls ?? new List<VRCExpressionsMenu.Control>()).SingleOrDefault(item => item != null && item.name == part && item.type == VRCExpressionsMenu.Control.ControlType.SubMenu && item.subMenu != null);
                if (existing != null)
                {
                    current = existing.subMenu;
                    if (current.controls == null) current.controls = new List<VRCExpressionsMenu.Control>();
                    continue;
                }

                current = EnsureMenuHasRoom(current, assetDir, plannedMenuPaths);
                var subMenu = ScriptableObject.CreateInstance<VRCExpressionsMenu>();
                subMenu.controls = new List<VRCExpressionsMenu.Control>();
                AvatarAuthoringCrudCore.EnsureAssetFolder(assetDir);
                var subPath = plannedMenuPaths.Dequeue();
                AssetDatabase.CreateAsset(subMenu, subPath);
                Undo.RegisterCreatedObjectUndo(subMenu, "Create submenu asset");
                current.controls.Add(new VRCExpressionsMenu.Control
                {
                    name = part,
                    type = VRCExpressionsMenu.Control.ControlType.SubMenu,
                    subMenu = subMenu
                });
                EditorUtility.SetDirty(current);
                current = subMenu;
            }
            return current;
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
            var existingOverflow = (menu?.controls ?? new List<VRCExpressionsMenu.Control>()).SingleOrDefault(item => item != null && item.name == "More" && item.type == VRCExpressionsMenu.Control.ControlType.SubMenu && item.subMenu != null);
            if (existingOverflow?.subMenu != null)
            {
                if (existingOverflow.subMenu.controls == null)
                {
                    existingOverflow.subMenu.controls = new List<VRCExpressionsMenu.Control>();
                }
                return EnsureMenuHasRoom(existingOverflow.subMenu, assetDir, plannedMenuPaths);
            }
            AvatarAuthoringCrudCore.EnsureAssetFolder(assetDir);
            var overflow = ScriptableObject.CreateInstance<VRCExpressionsMenu>();
            overflow.controls = new List<VRCExpressionsMenu.Control>();
            var overflowPath = plannedMenuPaths.Dequeue();
            AssetDatabase.CreateAsset(overflow, overflowPath);
            Undo.RegisterCreatedObjectUndo(overflow, "Create overflow submenu");
            var moved = menu.controls[menu.controls.Count - 1];
            menu.controls.RemoveAt(menu.controls.Count - 1);
            overflow.controls.Add(moved);
            menu.controls.Add(new VRCExpressionsMenu.Control
            {
                name = "More",
                type = VRCExpressionsMenu.Control.ControlType.SubMenu,
                subMenu = overflow
            });
            EditorUtility.SetDirty(overflow);
            EditorUtility.SetDirty(menu);
            return overflow;
        }

        

        private static bool MenuContainsControl(VRCExpressionsMenu menu, string menuPath, string controlName, string parameterName, int intValue, HashSet<int> visited, int depth)
        {
            var target = FindMenuByPath(menu, menuPath, visited, depth);
            return FindControlByName(target, controlName) != null;
        }

        private static VRCExpressionsMenu.Control FindControlByName(VRCExpressionsMenu menu, string controlName)
        {
            var matches = (menu?.controls ?? new List<VRCExpressionsMenu.Control>())
                .Where(control => control != null && string.Equals(control.name, controlName, StringComparison.Ordinal)).ToArray();
            if (matches.Length > 1) throw new InvalidOperationException("Expression control name is ambiguous in the requested menu: " + controlName);
            return matches.Length == 1 ? matches[0] : null;
        }

        private static void UpdateControl(VRCExpressionsMenu.Control control,
            VRCExpressionsMenu.Control.ControlType type, string parameterName, float value)
        {
            control.type = type;
            control.value = value;
            control.parameter = string.IsNullOrWhiteSpace(parameterName) ? null
                : new VRCExpressionsMenu.Control.Parameter { name = parameterName };
        }

        private static VRCExpressionsMenu FindMenuByPath(VRCExpressionsMenu menu, string menuPath, HashSet<int> visited, int depth)
        {
            if (menu == null || depth > 8 || !visited.Add(menu.GetInstanceID()))
            {
                return null;
            }
            var parts = menuPath.Split(new[] { '/' }, StringSplitOptions.RemoveEmptyEntries);
            return FindMenuByPathParts(menu, parts, 0, visited, depth);
        }

        private static VRCExpressionsMenu FindMenuByPathParts(VRCExpressionsMenu menu, string[] parts, int index, HashSet<int> visited, int depth)
        {
            if (index >= parts.Length)
            {
                return menu;
            }
            if (menu.controls == null)
            {
                return null;
            }
            var control = (menu?.controls ?? new List<VRCExpressionsMenu.Control>()).SingleOrDefault(item => item != null && item.name == parts[index] && item.type == VRCExpressionsMenu.Control.ControlType.SubMenu && item.subMenu != null);
            return control == null ? null : FindMenuByPathParts(control.subMenu, parts, index + 1, visited, depth + 1);
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_ensure_animator_state",
        PreviewMode = VRCForgePreviewMode.Explicit,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Ensure an FX animator parameter, layer, state, optional generated clip, and Any-State transition condition. Supports preview."
    )]
    public static class EnsureAnimatorStateTool
    {
        public class Parameters
        {
            [VRCForgeInput("Avatar hierarchy path.", IsRequired = false)] public string avatarPath { get; set; } = "";
            [VRCForgeInput("FX Animator layer name.", IsRequired = true)] public string layerName { get; set; } = "";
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
                var parameterType = AvatarAuthoringCrudCore.ParseAnimatorParameterType(@params["parameterType"]?.ToString() ?? "Int");
                var conditionMode = AvatarAuthoringCrudCore.ParseConditionMode(@params["conditionMode"]?.ToString() ?? "Equals");
                var threshold = @params["threshold"]?.Value<float?>() ?? 0f;
                var requestedWriteDefaults = @params["writeDefaults"]?.Value<bool?>();
                var timeParameterActive = @params["timeParameterActive"]?.Value<bool?>();
                var timeParameter = (@params["timeParameter"]?.ToString() ?? "").Trim();
                var preview = @params["preview"]?.Value<bool?>() ?? false;
                var expectedCheckpointAssetPaths = @params["expectedCheckpointAssetPaths"]?.ToObject<string[]>();
                if (string.IsNullOrWhiteSpace(layerName)) return VRCForgeToolResult.Failed("layerName is required.");
                if (string.IsNullOrWhiteSpace(stateName)) return VRCForgeToolResult.Failed("stateName is required.");
                if (string.IsNullOrWhiteSpace(parameterName)) return VRCForgeToolResult.Failed("parameterName is required.");

                var descriptor = AvatarAuthoringCrudCore.ResolveAvatarDescriptor(avatarPath);
                var assetDir = AvatarAuthoringCrudCore.NormalizeAssetDir(@params["assetDir"]?.ToString(), descriptor.name, GeneratedAssetPaths.Controllers);
                var animationAssetDir = AvatarAuthoringCrudCore.NormalizeAssetDir(@params["assetDir"]?.ToString(), descriptor.name, GeneratedAssetPaths.Animations);
                var controller = AvatarAuthoringCrudCore.GetFxController(descriptor);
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
                    : GeneratedAssetPaths.UniqueAssetPath($"{assetDir}/{AvatarAuthoringCrudCore.Sanitize(descriptor.name, "Avatar")}_FX.controller");
                var clipPath = existingState?.motion != null ? AssetDatabase.GetAssetPath(existingState.motion)
                    : GeneratedAssetPaths.UniqueAssetPath($"{animationAssetDir}/{AvatarAuthoringCrudCore.Sanitize(descriptor.name, "Avatar")}_{AvatarAuthoringCrudCore.Sanitize(layerName, "Layer")}_{AvatarAuthoringCrudCore.Sanitize(stateName, "State")}.anim");
                var plan = new
                {
                    action = "ensure_animator_state",
                    avatarPath = AvatarAuthoringCrudCore.GetTransformPath(descriptor.transform),
                    avatarName = descriptor.name,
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
                    checkpointAssetPaths = AvatarAuthoringCrudCore.CheckpointAssetPaths(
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
                AvatarAuthoringCrudCore.RequireExpectedCheckpointAssetPaths(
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
                    AvatarAuthoringCrudCore.EnsureNoBrokenFxReference(descriptor);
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
                controller = AvatarAuthoringCrudCore.EnsureFxController(descriptor, assetDir, plannedControllerPath);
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
                var parameterCreated = EnsureControllerParameter(controller, parameterName, parameterType);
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
                var transitionCreated = EnsureAnyStateTransition(layer.stateMachine, state, parameterName, conditionMode, threshold);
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
                if (controllerWasMissing && AvatarAuthoringCrudCore.GetFxController(descriptor) != readbackController)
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
                    fxControllerPath = controllerPath,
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

        internal static JObject ReadFxSceneReference(string sceneText, ulong descriptorId)
        {
            var blocks = System.Text.RegularExpressions.Regex.Matches(sceneText,
                @"(?m)^--- !u!114 &" + descriptorId.ToString(System.Globalization.CultureInfo.InvariantCulture)
                + @"\r?\n(?<body>[\s\S]*?)(?=^--- !u!|\z)");
            if (descriptorId == 0 || blocks.Count != 1)
                throw new InvalidOperationException("FX assignment requires one exact serialized scene descriptor block.");
            var layers = System.Text.RegularExpressions.Regex.Matches(blocks[0].Groups["body"].Value,
                @"(?m)^  baseAnimationLayers:(?<body>[\s\S]*?)(?=^  [A-Za-z_][A-Za-z0-9_]*:|\z)");
            if (layers.Count != 1) throw new InvalidOperationException("Serialized base animation layers are missing or ambiguous.");
            var matches = new List<string>();
            foreach (System.Text.RegularExpressions.Match item in System.Text.RegularExpressions.Regex.Matches(layers[0].Groups["body"].Value,
                @"(?m)^  - (?<body>[\s\S]*?)(?=^  - |\z)"))
            {
                var types = System.Text.RegularExpressions.Regex.Matches(item.Groups["body"].Value, @"(?m)^[ \t]*type:[ \t]*([0-9]+)[ \t]*\r?$");
                if (types.Count != 1) throw new InvalidOperationException("Serialized animation layer type is missing or ambiguous.");
                if (types[0].Groups[1].Value == ((int)VRCAvatarDescriptor.AnimLayerType.FX).ToString(System.Globalization.CultureInfo.InvariantCulture))
                    matches.Add(item.Groups["body"].Value);
            }
            if (matches.Count > 1) throw new InvalidOperationException("Serialized FX layer is ambiguous.");
            if (matches.Count == 0) return new JObject { ["fileID"] = 0L, ["guid"] = "" };
            var references = System.Text.RegularExpressions.Regex.Matches(matches[0], @"(?m)^    animatorController: \{(?<reference>[^}]+)\}");
            if (references.Count != 1) throw new InvalidOperationException("Serialized FX controller reference is missing or ambiguous.");
            var reference = references[0].Groups["reference"].Value;
            var ids = System.Text.RegularExpressions.Regex.Matches(reference, @"\bfileID:\s*(-?[0-9]+)");
            var guids = System.Text.RegularExpressions.Regex.Matches(reference, @"\bguid:\s*([a-fA-F0-9]{32})\b");
            if (ids.Count != 1 || guids.Count > 1 || !long.TryParse(ids[0].Groups[1].Value,
                System.Globalization.NumberStyles.Integer, System.Globalization.CultureInfo.InvariantCulture, out var fileId)
                || (fileId != 0 && guids.Count != 1))
                throw new InvalidOperationException("Serialized FX asset reference is invalid.");
            return new JObject { ["fileID"] = fileId, ["guid"] = guids.Count == 1 ? guids[0].Groups[1].Value : "" };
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
            AvatarAuthoringCrudCore.EnsureAssetFolder(assetDir);
            var clip = new AnimationClip { name = Path.GetFileNameWithoutExtension(path) };
            if (!writeDefaults) AnimatorWriteDefaults.AddTimingCurve(clip);
            AssetDatabase.CreateAsset(clip, path);
            Undo.RegisterCreatedObjectUndo(clip, "Create animator state clip");
            return clip;
        }
    }

    // Unity can reuse the previous source-file list on the first compile after a package upgrade.
    internal static class AnimatorWriteDefaults
    {
        private const string TimingPath = "__VRCForgeWriteDefaultsTiming";
        private const string TimingProperty = "VRCForgeWriteDefaultsTiming";

        internal static bool Resolve(AnimatorController controller, AnimatorControllerLayer targetLayer, bool? requested,
            AnimatorState existing = null, VRCAvatarDescriptor avatar = null)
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

        internal static bool IsAvatarFxController(VRCAvatarDescriptor avatar, AnimatorController controller) =>
            avatar != null && controller != null && (avatar.baseAnimationLayers ?? Array.Empty<VRCAvatarDescriptor.CustomAnimLayer>())
                .Any(slot => slot.type == VRCAvatarDescriptor.AnimLayerType.FX && !slot.isDefault && slot.animatorController == controller);

        internal static IEnumerable<bool> GetAvatarOrdinaryValues(VRCAvatarDescriptor avatar)
        {
            if (avatar == null || !avatar.customizeAnimationLayers) yield break;
            var slots = (avatar.baseAnimationLayers ?? Array.Empty<VRCAvatarDescriptor.CustomAnimLayer>())
                .Concat(avatar.specialAnimationLayers ?? Array.Empty<VRCAvatarDescriptor.CustomAnimLayer>());
            foreach (var slot in slots)
            {
                if (slot.isDefault || slot.type == VRCAvatarDescriptor.AnimLayerType.FX
                    || slot.type == VRCAvatarDescriptor.AnimLayerType.Additive) continue;
                var runtimeController = slot.animatorController;
                while (runtimeController is AnimatorOverrideController wrapper) runtimeController = wrapper.runtimeAnimatorController;
                if (!(runtimeController is AnimatorController controller)) continue;
                foreach (var value in controller.layers.SelectMany(OrdinaryValues)) yield return value;
            }
        }

        internal static bool HasEmptyMotion(Motion motion) => motion == null
            || (motion is AnimationClip clip && clip.empty)
            || (motion is BlendTree tree && tree.children.Any(child => HasEmptyMotion(child.motion)));

        internal static void RequireUsableMotion(string stateName, bool writeDefaults, bool emptyMotion)
        {
            if (!writeDefaults && emptyMotion)
                throw new InvalidOperationException($"Write Defaults is Off on state '{stateName}'. Use a non-empty motion clip (motionClipPath) before writing this state.");
        }

        internal static void AddTimingCurve(AnimationClip clip)
        {
            // A reserved, nonexistent binding keeps a generated placeholder non-empty without animating the avatar.
            var binding = EditorCurveBinding.FloatCurve(TimingPath, typeof(GameObject), TimingProperty);
            AnimationUtility.SetEditorCurve(clip, binding, AnimationCurve.Constant(0f, 1f / 60f, 0f));
        }

        internal static bool IsTimingCurve(EditorCurveBinding binding) => !binding.isPPtrCurve
            && binding.type == typeof(GameObject) && binding.path == TimingPath && binding.propertyName == TimingProperty;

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
