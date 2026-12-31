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
                .Where(item => item != null && item.gameObject.scene.IsValid() && item.gameObject.scene.isLoaded && !EditorUtility.IsPersistent(item));
            return DiagnosticViews.ResolveDescriptor(descriptors, avatarPath);
        }

        internal static VRCExpressionParameters.ValueType ParseExpressionParameterType(string value)
        {
            if (Enum.TryParse(value, true, out VRCExpressionParameters.ValueType parsed))
            {
                return parsed;
            }
            return VRCExpressionParameters.ValueType.Int;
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
    }

    [VRCForgeCommand(
        toolId: "vrc_ensure_expression_parameter",
        PreviewMode = VRCForgePreviewMode.Explicit,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = AvatarCommandDescriptions.EnsureExpressionParameter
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
                    checkpointAssetPaths = AnimatorControllerAssets.CheckpointAssetPaths(
                        new[] { assetPath, asset == null ? descriptor.gameObject.scene.path : null })
                };
                if (preview)
                {
                    return VRCForgeToolResult.Completed($"Preview: would ensure expression parameter '{parameterName}'.", new { ok = true, preview = true, plan });
                }
                AnimatorControllerAssets.RequireExpectedCheckpointAssetPaths(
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
        Summary = AvatarCommandDescriptions.EnsureExpressionMenuControl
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
                var placement = ExpressionMenuPlacement.Resolve(root, menuPath, assetDir, rootMenuAssetPath,
                    controlName, type == VRCExpressionsMenu.Control.ControlType.SubMenu);
                var newMenuAssetPaths = placement.NewMenuAssetPaths;
                var checkpointAssetPaths = AnimatorControllerAssets.CheckpointAssetPaths(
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
                    willCreateControl = placement.Control == null,
                    resolvedMenuPath = placement.ResolvedPath,
                    targetMenuAssetPath = placement.TargetAssetPath,
                    assetDir,
                    rootMenuAssetPath,
                    newMenuAssetPaths,
                    checkpointAssetPaths
                };
                if (preview)
                {
                    return VRCForgeToolResult.Completed($"Preview: would ensure menu control '{controlName}'.", new { ok = true, preview = true, plan });
                }
                AnimatorControllerAssets.RequireExpectedCheckpointAssetPaths(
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
                mutationStarted = true;
                root = AvatarAuthoringCrudCore.EnsureRootMenuAsset(descriptor, assetDir, rootMenuAssetPath);
                trackedRoot = root;
                transactionHandle = AssetDatabase.GetAssetPath(root);
                var target = placement.Apply(root, assetDir);
                Undo.RegisterCompleteObjectUndo(target, "Ensure expression menu control");
                var control = placement.Control;
                var created = control == null;
                if (created)
                {
                    target.controls ??= new List<VRCExpressionsMenu.Control>();
                    control = new VRCExpressionsMenu.Control { name = controlName };
                    target.controls.Add(control);
                }
                UpdateControl(control, type, parameterName, controlValue);
                if (type == VRCExpressionsMenu.Control.ControlType.SubMenu && control.subMenu == null)
                {
                    var subMenu = ScriptableObject.CreateInstance<VRCExpressionsMenu>();
                    subMenu.controls = new List<VRCExpressionsMenu.Control>();
                    var subPath = placement.ControlSubMenuPath;
                    AvatarAuthoringCrudCore.EnsureAssetFolder(assetDir);
                    AssetDatabase.CreateAsset(subMenu, subPath);
                    Undo.RegisterCreatedObjectUndo(subMenu, "Create submenu asset");
                    control.subMenu = subMenu;
                }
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
                    resolvedMenuPath = placement.ResolvedPath,
                    targetMenuAssetPath = placement.TargetAssetPath,
                    rootMenuPath = transactionHandle,
                    transaction
                });
            }
            catch (ExpressionMenuPlacement.Ambiguous ex)
            {
                return VRCForgeToolResult.RejectedBeforeMutation("ambiguous_menu_path", ex.Message,
                    "unity_core_tool", "preflight", details: new { candidates = ex.Candidates });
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

        private static void UpdateControl(VRCExpressionsMenu.Control control,
            VRCExpressionsMenu.Control.ControlType type, string parameterName, float value)
        {
            control.type = type;
            control.value = value;
            control.parameter = string.IsNullOrWhiteSpace(parameterName) ? null
                : new VRCExpressionsMenu.Control.Parameter { name = parameterName };
        }

    }

    // Preview and apply use the same page and list of new assets. Only pages created for
    // this owner are implicit continuations. Ordinary submenus require an explicit path.
    internal sealed class ExpressionMenuPlacement
    {
        internal sealed class Ambiguous : InvalidOperationException
        {
            internal readonly object[] Candidates;

            internal Ambiguous(string name, object[] candidates)
                : base("Expression menu name is ambiguous: " + name) => Candidates = candidates;
        }

        private readonly List<(string name, string path, int moveIndex)> steps = new();
        private readonly List<string> reserved = new();
        private VRCExpressionsMenu owner;
        internal VRCExpressionsMenu.Control Control { get; private set; }
        internal string ResolvedPath { get; private set; }
        internal string TargetAssetPath { get; private set; }
        internal string ControlSubMenuPath { get; private set; }
        internal string[] NewMenuAssetPaths => reserved.Skip(1).ToArray();

        private static string PageLabel(VRCExpressionsMenu menu) =>
            "VRCForge.MenuPage." + AssetDatabase.AssetPathToGUID(AssetDatabase.GetAssetPath(menu));

        private static IEnumerable<(VRCExpressionsMenu menu, string path)> Pages(VRCExpressionsMenu menu, string path)
        {
            var visited = new HashSet<VRCExpressionsMenu>();
            while (menu != null)
            {
                if (!visited.Add(menu)) throw new InvalidOperationException("Expression menu overflow contains a cycle.");
                yield return (menu, path);
                var label = PageLabel(menu);
                var link = menu.controls?.SingleOrDefault(c => c?.type == VRCExpressionsMenu.Control.ControlType.SubMenu
                    && c.subMenu != null && AssetDatabase.GetLabels(c.subMenu).Contains(label, StringComparer.OrdinalIgnoreCase));
                if (link == null) yield break;
                path = Join(path, link.name);
                menu = link.subMenu;
            }
        }

        private static string Join(string parent, string name) => string.IsNullOrEmpty(parent) ? name : parent + "/" + name;

        internal static ExpressionMenuPlacement Resolve(VRCExpressionsMenu root, string menuPath, string assetDir,
            string rootAssetPath, string controlName, bool createControlSubMenu)
        {
            var plan = new ExpressionMenuPlacement { owner = root, ResolvedPath = "", TargetAssetPath = rootAssetPath };
            plan.reserved.Add(rootAssetPath);
            var parts = menuPath.Replace('\\', '/').Split('/').Select(part => part.Trim()).Where(part => part.Length > 0).ToArray();
            for (var index = 0; index <= parts.Length; index++)
            {
                var final = index == parts.Length;
                var name = final ? controlName : parts[index];
                var pages = Pages(plan.owner, plan.ResolvedPath).ToArray();
                var matches = pages.SelectMany(page => (page.menu.controls ?? new List<VRCExpressionsMenu.Control>())
                    .Select((item, slot) => new { page, item, slot }).Where(hit => hit.item?.name == name)).ToArray();
                if (matches.Length > 1)
                    throw new Ambiguous(name, matches.Select(hit => new
                    {
                        menuPath = hit.page.path, menuAssetPath = AssetDatabase.GetAssetPath(hit.page.menu),
                        controlIndex = hit.slot, controlType = hit.item.type.ToString(),
                        subMenuAssetPath = hit.item.subMenu == null ? "" : AssetDatabase.GetAssetPath(hit.item.subMenu)
                    }).ToArray());
                if (matches.Length == 0)
                {
                    if (pages.Length > 0)
                    {
                        var page = pages.FirstOrDefault(p => (p.menu.controls?.Count ?? 0) < VRCExpressionsMenu.MAX_CONTROLS);
                        if (page.menu == null) page = pages.Last();
                        plan.owner = page.menu;
                        plan.ResolvedPath = page.path;
                        plan.TargetAssetPath = AssetDatabase.GetAssetPath(page.menu);
                        plan.EnsureMenuHasRoom(assetDir, name);
                    }
                    for (; index < parts.Length; index++) plan.AddMenu(assetDir, parts[index], -1);
                    break;
                }
                var match = matches[0];
                if (final)
                {
                    plan.owner = match.page.menu;
                    plan.ResolvedPath = match.page.path;
                    plan.TargetAssetPath = AssetDatabase.GetAssetPath(plan.owner);
                    plan.Control = match.item;
                    break;
                }
                if (match.item.type != VRCExpressionsMenu.Control.ControlType.SubMenu || match.item.subMenu == null)
                    throw new InvalidOperationException("The requested menu segment is not a linked submenu: " + name);
                plan.ResolvedPath = Join(match.page.path, name);
                plan.owner = match.item.subMenu;
            }
            if (createControlSubMenu && plan.Control?.subMenu == null)
                plan.ControlSubMenuPath = plan.Reserve(assetDir, controlName);
            return plan;
        }

        private string Reserve(string assetDir, string name) => GeneratedAssetPaths.ReserveAssetPath(
            $"{assetDir}/{AvatarAuthoringCrudCore.Sanitize(name, "Menu")}_SubMenu.asset",
            reserved, GeneratedAssetPaths.UniqueAssetPath);

        private void AddMenu(string assetDir, string name, int moveIndex)
        {
            TargetAssetPath = Reserve(assetDir, moveIndex < 0 ? name : "Overflow");
            steps.Add((name, TargetAssetPath, moveIndex));
            ResolvedPath = Join(ResolvedPath, name);
        }

        private void EnsureMenuHasRoom(string assetDir, string requestedName)
        {
            var controls = owner.controls;
            if (controls == null || controls.Count < VRCExpressionsMenu.MAX_CONTROLS) return;
            if (controls.Count > VRCExpressionsMenu.MAX_CONTROLS)
                throw new InvalidOperationException("The expression menu already exceeds the SDK control limit.");
            var name = "More";
            for (var n = 2; requestedName == name || controls.Any(c => c?.name == name); n++) name = "More " + n;
            var move = controls.FindLastIndex(c => c != null && c.type != VRCExpressionsMenu.Control.ControlType.SubMenu);
            AddMenu(assetDir, name, move < 0 ? controls.Count - 1 : move);
        }

        internal VRCExpressionsMenu Apply(VRCExpressionsMenu root, string assetDir)
        {
            var target = owner ?? root;
            foreach (var step in steps)
            {
                AvatarAuthoringCrudCore.EnsureAssetFolder(assetDir);
                Undo.RegisterCompleteObjectUndo(target, "Add expression submenu");
                target.controls ??= new List<VRCExpressionsMenu.Control>();
                var child = ScriptableObject.CreateInstance<VRCExpressionsMenu>();
                child.controls = new List<VRCExpressionsMenu.Control>();
                if (step.moveIndex >= 0)
                {
                    child.controls.Add(target.controls[step.moveIndex]);
                    target.controls.RemoveAt(step.moveIndex);
                }
                AssetDatabase.CreateAsset(child, step.path);
                Undo.RegisterCreatedObjectUndo(child, "Create expression submenu");
                if (step.moveIndex >= 0) AssetDatabase.SetLabels(child, new[] { PageLabel(target) });
                target.controls.Add(new VRCExpressionsMenu.Control
                {
                    name = step.name, type = VRCExpressionsMenu.Control.ControlType.SubMenu, subMenu = child
                });
                EditorUtility.SetDirty(target);
                target = child;
            }
            return target;
        }
    }
}
