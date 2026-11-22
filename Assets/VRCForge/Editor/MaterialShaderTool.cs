using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using System.Text;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    [VRCForgeCommand(
        toolId: "vrc_set_material_shader",
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Preview or assign persistent project materials to named shaders, preserving authored render queue and override tags. When to use: one exact material selector, bounded pure asset assignments, keywordChanges, or declared scalar propertyChanges on one saved independent material. When NOT to use: renderer batches, mixed edit modes, or a material without persistent Assets identity."
    )]
    public static class MaterialShaderTool
    {
        private const string ResultSchema = "vrcforge.material_shader_assignment.v1";
        private const int MaxDependencyCandidates = 4096;
        private const int MaxImpactItems = 128;

        // Unity's shader setter resets authored render state. Copy only these
        // native serialized fields; raw -1 must continue to mean shader default.
        internal static JObject CaptureMaterialRenderState(Material material)
        {
            if (material == null) throw new InvalidOperationException("Material render state requires a resolved material.");
            var serialized = JObject.Parse(EditorJsonUtility.ToJson(material));
            var nativeMaterial = serialized["Material"] as JObject;
            var queue = nativeMaterial?["m_CustomRenderQueue"];
            var tags = nativeMaterial?["stringTagMap"];
            if (queue == null || queue.Type != JTokenType.Integer || tags == null
                || (tags.Type != JTokenType.Object && tags.Type != JTokenType.Array))
            {
                var shape = new JObject {
                    ["topLevelPropertyNames"] = new JArray(serialized.Properties().Take(64).Select(p => p.Name)),
                    ["topLevelPropertyCount"] = serialized.Count,
                    ["propertyNamesTruncated"] = serialized.Count > 64,
                    ["MaterialType"] = serialized["Material"] == null ? "Missing" : serialized["Material"].Type.ToString(),
                    ["materialPropertyNames"] = nativeMaterial == null ? new JArray() : new JArray(nativeMaterial.Properties().Take(64).Select(p => p.Name)),
                    ["m_CustomRenderQueueType"] = queue == null ? "Missing" : queue.Type.ToString(),
                    ["stringTagMapType"] = tags == null ? "Missing" : tags.Type.ToString()
                };
                throw new InvalidOperationException("Authored material render queue and override tags cannot be inspected. Native JSON shape: "
                    + shape.ToString(Newtonsoft.Json.Formatting.None));
            }
            return new JObject { ["m_CustomRenderQueue"] = queue.DeepClone(), ["stringTagMap"] = tags.DeepClone() };
        }

        internal static void RestoreMaterialRenderState(Material material, JObject expected)
        {
            var nativeSerialized = new JObject { ["Material"] = expected.DeepClone() };
            EditorJsonUtility.FromJsonOverwrite(nativeSerialized.ToString(Newtonsoft.Json.Formatting.None), material);
            VerifyMaterialRenderState(material, expected);
        }

        internal static void VerifyMaterialRenderState(Material material, JObject expected)
        {
            if (!JToken.DeepEquals(CaptureMaterialRenderState(material), expected))
                throw new InvalidOperationException("Material shader assignment changed the authored render queue or override tags.");
        }

        public class Parameters
        {
            [VRCForgeInput("1..32 declared Int/Float/Range property edits on one independent material; exclusive with shader, keyword, batch, and renderer selectors.", IsRequired = false)] public object[] propertyChanges { get; set; }
            [VRCForgeInput("Optional explicit render queue -1 (shader default) or 0..5000, only with propertyChanges.", IsRequired = false)] public int? renderQueue { get; set; }
            [VRCForgeInput("Sealed scalar preview material, shader, state and shared-impact evidence.", IsRequired = false)] public object expectedPropertyEvidence { get; set; }
            [VRCForgeInput("Keyword-only edits for one independent material, exclusive with shader assignment and renderer selectors.", IsRequired = false)] public object[] keywordChanges { get; set; }
            [VRCForgeInput("Sealed keyword preview identity and effective state.", IsRequired = false)] public object expectedKeywordEvidence { get; set; }
            [VRCForgeInput("Optional 1..128 pure asset shader assignments; mutually exclusive with single fields. Maximum sealed payload 512 KiB.", IsRequired = false)] public object[] assignments { get; set; }
            [VRCForgeInput("Full batch preview evidence.", IsRequired = false)] public object[] expectedAssignments { get; set; }
            [VRCForgeInput("Digest of the ordered batch preview.", IsRequired = false)] public string expectedPreviewDigest { get; set; } = "";
            [VRCForgeInput("Target shader name; required for single assignment.", IsRequired = false)] public string shaderName { get; set; } = "";
            [VRCForgeInput("Optional exact shader asset path.", IsRequired = false)] public string shaderAssetPath { get; set; } = "";
            [VRCForgeInput("Either renderer hierarchy path or persistent material path is required.", IsRequired = false)] public string rendererPath { get; set; } = "";
            [VRCForgeInput("Optional renderer component identity.", IsRequired = false)] public string rendererComponentId { get; set; } = "";
            [VRCForgeInput("Persistent material asset path when not targeting a renderer.", IsRequired = false)] public string materialAssetPath { get; set; } = "";
            [VRCForgeInput("Material slot index for a renderer target.", IsRequired = false)] public int? slotIndex { get; set; } = 0;
            [VRCForgeInput("Exact active Unity project root.", IsRequired = false)] public string expectedProjectPath { get; set; } = "";
            [VRCForgeInput("Return a non-mutating assignment preview.", IsRequired = false)] public bool? preview { get; set; } = false;
            [VRCForgeInput("Save the material asset during apply.", IsRequired = false)] public bool? saveAssets { get; set; } = true;
            [VRCForgeInput("Expected current material shader name from preview.", IsRequired = false)] public string expectedBeforeShader { get; set; } = "";
            [VRCForgeInput("Expected current shader asset path from preview.", IsRequired = false)] public string expectedBeforeShaderAssetPath { get; set; } = "";
            [VRCForgeInput("Expected current shader asset GUID from preview.", IsRequired = false)] public string expectedBeforeShaderAssetGuid { get; set; } = "";
            [VRCForgeInput("Expected persistent material asset path from preview.", IsRequired = false)] public string expectedMaterialAssetPath { get; set; } = "";
            [VRCForgeInput("Expected persistent material asset GUID from preview.", IsRequired = false)] public string expectedMaterialAssetGuid { get; set; } = "";
            [VRCForgeInput("Expected persistent material file digest from preview.", IsRequired = false)] public string expectedMaterialFileDigest { get; set; } = "";
            [VRCForgeInput("Expected shared-material impact digest from preview.", IsRequired = false)] public string expectedSharedImpactDigest { get; set; } = "";
            [VRCForgeInput("Expected renderer scene path from preview.", IsRequired = false)] public string expectedRendererScenePath { get; set; } = "";
            [VRCForgeInput("Expected renderer scene GUID from preview.", IsRequired = false)] public string expectedRendererSceneGuid { get; set; } = "";
            [VRCForgeInput("Expected renderer scene handle from preview.", IsRequired = false)] public int? expectedRendererSceneHandle { get; set; }
            [VRCForgeInput("Expected renderer component identity from preview.", IsRequired = false)] public string expectedRendererComponentId { get; set; } = "";
            [VRCForgeInput("Expected renderer component type from preview.", IsRequired = false)] public string expectedRendererComponentType { get; set; } = "";
            [VRCForgeInput("Expected renderer component index from preview.", IsRequired = false)] public int? expectedRendererComponentIndex { get; set; }
            [VRCForgeInput("Expected resolved target shader asset path from preview.", IsRequired = false)] public string expectedShaderAssetPath { get; set; } = "";
            [VRCForgeInput("Expected resolved target shader asset GUID from preview.", IsRequired = false)] public string expectedShaderAssetGuid { get; set; } = "";
        }

        public static object HandleCommand(JObject @params)
        {
            if (@params?["propertyChanges"] != null || @params?["renderQueue"] != null) return MaterialScalarPropertyEdit.HandleCommand(@params);
            if (@params?["keywordChanges"] != null) return UnityMaterialKeywordEdit.HandleCommand(@params);
            if (@params?["assignments"] != null) return UnityMaterialShaderBatch.HandleCommand(@params);
            return HandleSingleCommand(@params, null);
        }

        internal static object HandleSingleCommand(JObject @params, BatchSharedMaterialImpact context)
        {
            Material mutatedMaterial = null;
            Shader beforeShaderForRestore = null;
            MaterialAssetEvidence evidenceForRestore = null;
            byte[] beforeBytes = null;
            var undoGroup = -1;
            var mutationStarted = false;
            var mutationApplied = false;
            var failurePhase = "pre_mutation_validation";
            try
            {
                var shaderName = (@params?["shaderName"]?.ToString() ?? string.Empty).Trim();
                var shaderAssetPath = NormalizeOptionalAssetPath(@params?["shaderAssetPath"]?.ToString(), allowPackages: true);
                var rendererPath = (@params?["rendererPath"]?.ToString() ?? string.Empty).Trim();
                var rendererComponentId = NormalizeHex(@params?["rendererComponentId"]?.ToString(), 64, allowEmpty: true);
                var materialAssetPath = NormalizeOptionalAssetPath(@params?["materialAssetPath"]?.ToString(), allowPackages: false);
                var expectedBeforeShader = (@params?["expectedBeforeShader"]?.ToString() ?? string.Empty).Trim();
                var expectedBeforeShaderAssetPath = NormalizeOptionalAssetPath(@params?["expectedBeforeShaderAssetPath"]?.ToString(), allowPackages: true);
                var expectedBeforeShaderAssetGuid = NormalizeHex(@params?["expectedBeforeShaderAssetGuid"]?.ToString(), 32, allowEmpty: true);
                var expectedMaterialAssetPath = NormalizeOptionalAssetPath(@params?["expectedMaterialAssetPath"]?.ToString(), allowPackages: false);
                var expectedMaterialAssetGuid = NormalizeHex(@params?["expectedMaterialAssetGuid"]?.ToString(), 32, allowEmpty: true);
                var expectedMaterialFileDigest = NormalizeHex(@params?["expectedMaterialFileDigest"]?.ToString(), 64, allowEmpty: true);
                var expectedSharedImpactDigest = NormalizeHex(@params?["expectedSharedImpactDigest"]?.ToString(), 64, allowEmpty: true);
                var expectedRendererScenePath = NormalizeOptionalAssetPath(@params?["expectedRendererScenePath"]?.ToString(), allowPackages: false);
                var expectedRendererSceneGuid = NormalizeHex(@params?["expectedRendererSceneGuid"]?.ToString(), 32, allowEmpty: true);
                var expectedRendererSceneHandle = @params?["expectedRendererSceneHandle"]?.Value<int?>() ?? -1;
                var expectedRendererComponentId = NormalizeHex(@params?["expectedRendererComponentId"]?.ToString(), 64, allowEmpty: true);
                var expectedRendererComponentType = (@params?["expectedRendererComponentType"]?.ToString() ?? string.Empty).Trim();
                var expectedRendererComponentIndex = @params?["expectedRendererComponentIndex"]?.Value<int?>() ?? -1;
                var expectedShaderAssetPath = NormalizeOptionalAssetPath(@params?["expectedShaderAssetPath"]?.ToString(), allowPackages: true);
                var expectedShaderAssetGuid = NormalizeHex(@params?["expectedShaderAssetGuid"]?.ToString(), 32, allowEmpty: true);
                var expectedProjectPath = (@params?["expectedProjectPath"]?.ToString() ?? string.Empty).Trim();
                var slotIndex = @params?["slotIndex"]?.Value<int?>() ?? 0;
                var preview = @params?["preview"]?.Value<bool?>() ?? false;
                var saveAssets = @params?["saveAssets"]?.Value<bool?>() ?? true;

                if (string.IsNullOrWhiteSpace(shaderName))
                {
                    return RejectBeforeMutation("shaderName is required.");
                }
                if (!MatchesCurrentProject(expectedProjectPath))
                {
                    return RejectBeforeMutation("The selected Unity project does not match the active editor instance.");
                }

                if (!string.IsNullOrWhiteSpace(rendererPath) && !string.IsNullOrWhiteSpace(materialAssetPath))
                {
                    return RejectBeforeMutation("rendererPath and materialAssetPath cannot be combined.");
                }
                if (!string.IsNullOrWhiteSpace(materialAssetPath) && !string.IsNullOrWhiteSpace(rendererComponentId))
                {
                    return RejectBeforeMutation("rendererComponentId cannot be combined with materialAssetPath.");
                }

                if (!preview
                    && (string.IsNullOrWhiteSpace(expectedBeforeShader)
                        || string.IsNullOrWhiteSpace(expectedMaterialAssetPath)
                        || string.IsNullOrWhiteSpace(expectedMaterialAssetGuid)
                        || string.IsNullOrWhiteSpace(expectedMaterialFileDigest)
                        || string.IsNullOrWhiteSpace(expectedSharedImpactDigest)
                        || @params?["expectedBeforeShaderAssetPath"] == null
                        || @params?["expectedBeforeShaderAssetGuid"] == null
                        || @params?["expectedShaderAssetPath"] == null
                        || @params?["expectedShaderAssetGuid"] == null
                        || (!string.IsNullOrWhiteSpace(rendererPath)
                            && (@params?["expectedRendererScenePath"] == null
                                || @params?["expectedRendererSceneGuid"] == null
                                || expectedRendererSceneHandle == 0
                                || string.IsNullOrWhiteSpace(expectedRendererComponentId)
                                || string.IsNullOrWhiteSpace(expectedRendererComponentType)
                                || expectedRendererComponentIndex < 0))))
                {
                    return RejectBeforeMutation("Verified material and shader preconditions are required for apply.");
                }

                if (!preview && !saveAssets)
                {
                    return RejectBeforeMutation("saveAssets must be true for apply.");
                }

                var shader = ResolveShader(shaderName, shaderAssetPath);
                if (shader == null)
                {
                    return RejectBeforeMutation("The requested shader could not be resolved.");
                }
                var resolvedShaderAssetPath = NormalizeResolvedShaderAssetPath(AssetDatabase.GetAssetPath(shader));
                var resolvedShaderAssetGuid = string.IsNullOrWhiteSpace(resolvedShaderAssetPath)
                    ? string.Empty
                    : NormalizeHex(AssetDatabase.AssetPathToGUID(resolvedShaderAssetPath), 32, allowEmpty: false);
                if (!preview
                    && (!string.Equals(resolvedShaderAssetPath, expectedShaderAssetPath, StringComparison.Ordinal)
                        || !string.Equals(resolvedShaderAssetGuid, expectedShaderAssetGuid, StringComparison.OrdinalIgnoreCase)))
                {
                    return RejectBeforeMutation("The resolved shader asset no longer matches the verified preview.");
                }

                var target = ResolveMaterialTarget(rendererPath, rendererComponentId, materialAssetPath, slotIndex);
                if (target.material == null)
                {
                    return RejectBeforeMutation("Material target could not be resolved.");
                }

                var materialEvidence = InspectWritableMaterialAsset(target.material);
                var beforeRenderState = CaptureMaterialRenderState(target.material);
                var capabilityFailure = PreflightShaderAssignment(target.material, shader);
                if (capabilityFailure != null)
                    return VRCForgeToolResult.RejectedBeforeMutation("material_shader_assignment_not_supported",
                        "The material cannot independently accept the requested shader.", "unity_core_tool", "shader_capability_preflight", false,
                        new { failureDetails = capabilityFailure });
                var persistentMaterialPath = materialEvidence.assetPath;
                var beforeShaderObject = target.material.shader;
                var beforeShader = beforeShaderObject != null ? beforeShaderObject.name : string.Empty;
                var beforeShaderAssetPath = beforeShaderObject != null
                    ? NormalizeResolvedShaderAssetPath(AssetDatabase.GetAssetPath(beforeShaderObject))
                    : string.Empty;
                var beforeShaderAssetGuid = string.IsNullOrWhiteSpace(beforeShaderAssetPath)
                    ? string.Empty
                    : NormalizeHex(AssetDatabase.AssetPathToGUID(beforeShaderAssetPath), 32, allowEmpty: false);
                if (!string.IsNullOrWhiteSpace(expectedBeforeShader)
                    && (!string.Equals(beforeShader, expectedBeforeShader, StringComparison.Ordinal)
                        || !string.Equals(beforeShaderAssetPath, expectedBeforeShaderAssetPath, StringComparison.Ordinal)
                        || !string.Equals(beforeShaderAssetGuid, expectedBeforeShaderAssetGuid, StringComparison.OrdinalIgnoreCase)))
                {
                    return RejectBeforeMutation("The material shader no longer matches the verified preview.");
                }
                if (!preview
                    && (!string.Equals(persistentMaterialPath, expectedMaterialAssetPath, StringComparison.Ordinal)
                        || !string.Equals(materialEvidence.assetGuid, expectedMaterialAssetGuid, StringComparison.OrdinalIgnoreCase)
                        || !string.Equals(materialEvidence.fileDigest, expectedMaterialFileDigest, StringComparison.OrdinalIgnoreCase)))
                {
                    return RejectBeforeMutation("The material asset no longer matches the verified preview.");
                }
                if (!preview
                    && !string.IsNullOrWhiteSpace(rendererPath)
                    && (!string.Equals(target.rendererScenePath, expectedRendererScenePath, StringComparison.Ordinal)
                        || !string.Equals(target.rendererSceneGuid, expectedRendererSceneGuid, StringComparison.OrdinalIgnoreCase)
                        || target.rendererSceneHandle != expectedRendererSceneHandle
                        || !string.Equals(target.rendererComponentId, expectedRendererComponentId, StringComparison.OrdinalIgnoreCase)
                        || !string.Equals(target.rendererComponentType, expectedRendererComponentType, StringComparison.Ordinal)
                        || target.rendererComponentIndex != expectedRendererComponentIndex))
                {
                    return RejectBeforeMutation("The renderer component no longer matches the verified preview.");
                }

                var sharedImpactResult = ResolveSharedMaterialImpact(target.material, materialEvidence, context);
                var sharedImpact = sharedImpactResult.impact;
                var sharedImpactDigest = sharedImpactResult.digest;
                var sharedImpactDisplayDigest = sharedImpactResult.displayDigest;
                var sharedImpactTailDigest = sharedImpactResult.tailDigest;
                if (!preview && !string.Equals(sharedImpactDigest, expectedSharedImpactDigest, StringComparison.OrdinalIgnoreCase))
                {
                    return RejectBeforeMutation("Shared material impact changed after the verified preview.");
                }
                var wouldChange = beforeShaderObject != shader;
                var changed = false;
                var materialFileDigestAfter = materialEvidence.fileDigest;
                if (!preview && wouldChange)
                {
                    if (!string.Equals(ComputeFileSha256(materialEvidence.filePath), materialEvidence.fileDigest, StringComparison.OrdinalIgnoreCase))
                    {
                        return RejectBeforeMutation("The material file changed after the verified preview.");
                    }
                    mutatedMaterial = target.material;
                    beforeShaderForRestore = beforeShaderObject;
                    evidenceForRestore = materialEvidence;
                    beforeBytes = File.ReadAllBytes(materialEvidence.filePath);
                    Undo.IncrementCurrentGroup();
                    undoGroup = Undo.GetCurrentGroup();
                    Undo.SetCurrentGroupName("Set VRCForge material shader");
                    Undo.RegisterCompleteObjectUndo(target.material, "Set VRCForge material shader");
                    mutationStarted = true;
                    failurePhase = "unity_mutation";
                    target.material.shader = shader;
                    mutationApplied = true;
                    RestoreMaterialRenderState(target.material, beforeRenderState);
                    EditorUtility.SetDirty(target.material);
                    failurePhase = "asset_save";
                    AssetDatabase.SaveAssetIfDirty(target.material);
                    if (EditorUtility.IsDirty(target.material))
                    {
                        throw new InvalidOperationException("Material asset remained dirty after save.");
                    }
                    materialFileDigestAfter = ComputeFileSha256(materialEvidence.filePath);
                    if (string.Equals(materialFileDigestAfter, materialEvidence.fileDigest, StringComparison.OrdinalIgnoreCase))
                    {
                        throw new InvalidOperationException("Material file did not change after save.");
                    }
                    changed = true;
                }

                failurePhase = "persisted_readback";
                var readback = AssetDatabase.LoadAssetAtPath<Material>(persistentMaterialPath);
                var readbackShader = readback != null && readback.shader != null
                    ? readback.shader.name
                    : string.Empty;
                var verified = preview
                    || (readback != null
                        && readback.shader == shader
                        && string.Equals(readbackShader, shader.name, StringComparison.Ordinal)
                        && !EditorUtility.IsDirty(readback)
                        && string.Equals(ComputeFileSha256(materialEvidence.filePath), materialFileDigestAfter, StringComparison.OrdinalIgnoreCase));
                if (!verified)
                {
                    throw new InvalidOperationException("Material shader readback did not match the requested shader.");
                }
                VerifyMaterialRenderState(readback, beforeRenderState);
                if (mutationStarted)
                {
                    Undo.CollapseUndoOperations(undoGroup);
                }

                var readbackShaderObject = readback != null ? readback.shader : null;
                var readbackShaderAssetPath = readbackShaderObject != null
                    ? NormalizeResolvedShaderAssetPath(AssetDatabase.GetAssetPath(readbackShaderObject))
                    : string.Empty;
                var readbackShaderAssetGuid = string.IsNullOrWhiteSpace(readbackShaderAssetPath)
                    ? string.Empty
                    : NormalizeHex(AssetDatabase.AssetPathToGUID(readbackShaderAssetPath), 32, allowEmpty: false);
                var beforePayload = new
                {
                    shader = beforeShader,
                    shaderAssetPath = beforeShaderAssetPath,
                    shaderAssetGuid = beforeShaderAssetGuid,
                    materialFileDigest = materialEvidence.fileDigest,
                    renderState = beforeRenderState
                };
                var afterPayload = new
                {
                    shader = readbackShader,
                    shaderAssetPath = readbackShaderAssetPath,
                    shaderAssetGuid = readbackShaderAssetGuid,
                    materialFileDigest = materialFileDigestAfter,
                    renderState = CaptureMaterialRenderState(readback)
                };

                return VRCForgeToolResult.Completed(
                    preview ? "Material shader preview completed." : "Material shader assignment applied.",
                    new
                    {
                        schema = ResultSchema,
                        ok = true,
                        preview,
                        changed,
                        wouldChange,
                        saved = !preview && changed,
                        verified,
                        mutationStarted,
                        committed = true,
                        commitState = changed ? "committed" : "no_change",
                        checkpointRecoveryRequired = false,
                        temporaryCleanupRequired = false,
                        rendererPath = target.rendererPath,
                        rendererScenePath = target.rendererScenePath,
                        rendererSceneGuid = target.rendererSceneGuid,
                        rendererSceneHandle = target.rendererSceneHandle,
                        rendererComponentId = target.rendererComponentId,
                        rendererComponentType = target.rendererComponentType,
                        rendererComponentIndex = target.rendererComponentIndex,
                        materialAssetPath = persistentMaterialPath,
                        materialAssetGuid = materialEvidence.assetGuid,
                        materialFileDigestBefore = materialEvidence.fileDigest,
                        materialFileDigestAfter,
                        slotIndex = target.slotIndex,
                        materialName = target.material.name,
                        expectedBeforeShader,
                        beforeShader,
                        beforeShaderAssetPath,
                        beforeShaderAssetGuid,
                        requestedShader = shader.name,
                        afterShader = preview ? shader.name : readbackShader,
                        shaderAssetPath = resolvedShaderAssetPath,
                        shaderAssetGuid = resolvedShaderAssetGuid,
                        sharedImpact,
                        sharedImpactDigestSchema = "vrcforge.material_shader_impact.v2",
                        sharedImpactDigest,
                        sharedImpactDisplayDigest,
                        sharedImpactTailDigest,
                        before = beforePayload,
                        after = afterPayload,
                        affected = new
                        {
                            count = sharedImpact.loadedRendererSlotCount,
                            items = sharedImpact.loadedRendererSlots.Take(20).ToArray(),
                            handle = materialEvidence.assetGuid
                        }
                    });
            }
            catch (Exception ex)
            {
                if (!mutationStarted)
                {
                    return VRCForgeToolResult.RejectedBeforeMutation("material_shader_rejected",
                        ex.Message,
                        "unity_core_tool",
                        failurePhase,
                        false,
                        new { exceptionType = ex.GetType().FullName },
                        exception: ex);
                }
                var restored = RestoreMaterialPreState(
                    mutatedMaterial,
                    beforeShaderForRestore,
                    evidenceForRestore,
                    beforeBytes,
                    undoGroup);
                return VRCForgeToolResult.FailedWithException("material_shader_failed_after_mutation",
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
                        materialAssetPath = evidenceForRestore != null ? evidenceForRestore.assetPath : string.Empty,
                        exceptionType = ex.GetType().FullName
                    });
            }
        }

        internal static JObject PreflightShaderAssignment(Material material, Shader requested, IReadOnlyDictionary<Material, Shader> assignments = null)
        {
            if (material == null || requested == null) throw new InvalidOperationException("Shader capability preflight requires resolved material and shader.");
            var parent = material.parent;
            string reason = null;
            if (material.isVariant && parent == null) reason = "material_variant_parent_missing";
            else if (material.isVariant && material.shader != requested) reason = "material_variant_inherits_shader";
            if (reason == null && material.isVariant && assignments != null)
            {
                var visited = new HashSet<Material>();
                for (var ancestor = parent; ancestor != null; ancestor = ancestor.parent)
                {
                    if (!visited.Add(ancestor) || visited.Count > 128) { reason = "material_parent_chain_unresolved"; break; }
                    if (assignments.TryGetValue(ancestor, out var planned) && planned != requested)
                    { reason = "batch_ancestor_shader_conflict"; break; }
                }
            }
            if (reason == null && material.shader == requested) return null;
            if (reason == null)
            {
                // Invocation-owned transient object; never persisted or attached to a renderer.
                Material probe = null;
                try
                {
                    probe = new Material(material) { hideFlags = HideFlags.HideAndDontSave };
                    probe.shader = requested;
                    if (probe.shader != requested) reason = "shader_setter_did_not_apply";
                }
                catch (Exception) { reason = "shader_setter_preflight_failed"; }
                finally { if (probe != null) UnityEngine.Object.DestroyImmediate(probe); }
            }
            if (reason == null) return null;
            var parentPath = parent == null ? "" : AssetDatabase.GetAssetPath(parent);
            return new JObject { ["reason"] = reason, ["materialAssetPath"] = AssetDatabase.GetAssetPath(material),
                ["materialAssetGuid"] = AssetDatabase.AssetPathToGUID(AssetDatabase.GetAssetPath(material)),
                ["requestedShader"] = requested.name, ["currentShader"] = material.shader == null ? null : material.shader.name,
                ["isVariant"] = material.isVariant, ["parentMaterialAssetPath"] = parentPath,
                ["parentMaterialAssetGuid"] = string.IsNullOrEmpty(parentPath) ? "" : AssetDatabase.AssetPathToGUID(parentPath),
                ["options"] = new JArray("Keep the inherited shader.", "Explicitly flatten an independent copy in a separately approved operation, then preview again.", "Review the parent's shared impact before any separately approved parent change.") };
        }

        private static object RejectBeforeMutation(string message)
        {
            return VRCForgeToolResult.RejectedBeforeMutation(
                "material_shader_rejected",
                message,
                "unity_core_tool",
                "pre_mutation_validation",
                false);
        }

        private static bool RestoreMaterialPreState(
            Material material,
            Shader beforeShader,
            MaterialAssetEvidence evidence,
            byte[] originalBytes,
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
            if (material == null || evidence == null || originalBytes == null)
            {
                return false;
            }

            var tempPath = evidence.filePath + ".vrcforge-restore-" + Guid.NewGuid().ToString("N") + ".tmp";
            try
            {
                File.WriteAllBytes(tempPath, originalBytes);
                File.Replace(tempPath, evidence.filePath, null);
                AssetDatabase.ImportAsset(
                    evidence.assetPath,
                    ImportAssetOptions.ForceSynchronousImport | ImportAssetOptions.ForceUpdate);
                var restored = AssetDatabase.LoadAssetAtPath<Material>(evidence.assetPath);
                var restoredShader = restored != null ? restored.shader : null;
                return restored != null
                    && restoredShader == beforeShader
                    && string.Equals(ComputeFileSha256(evidence.filePath), evidence.fileDigest, StringComparison.OrdinalIgnoreCase)
                    && File.ReadAllBytes(evidence.filePath).SequenceEqual(originalBytes);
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
                    // The returned failure keeps cleanup state conservative.
                }
            }
        }

        internal static Shader ResolveShader(string shaderName, string shaderAssetPath)
        {
            if (!string.IsNullOrWhiteSpace(shaderAssetPath))
            {
                return LoadShaderAtAssetPath(shaderAssetPath, shaderName);
            }

            var shader = Shader.Find(shaderName);
            if (shader != null)
            {
                return shader;
            }

            var leafName = shaderName.Split('/').LastOrDefault() ?? shaderName;
            var guids = AssetDatabase.FindAssets($"{leafName} t:Shader", new[] { "Assets", "Packages" })
                .Concat(AssetDatabase.FindAssets("t:Shader", new[] { "Assets", "Packages" }))
                .Distinct();
            foreach (var guid in guids)
            {
                var path = AssetDatabase.GUIDToAssetPath(guid);
                var candidate = LoadShaderAtAssetPath(path, shaderName);
                if (candidate != null)
                {
                    return candidate;
                }
            }

            return null;
        }

        private static Shader LoadShaderAtAssetPath(string shaderAssetPath, string shaderName)
        {
            if (string.IsNullOrWhiteSpace(shaderAssetPath))
            {
                return null;
            }

            var candidate = AssetDatabase.LoadAssetAtPath<Shader>(shaderAssetPath);
            if (candidate == null)
            {
                return null;
            }

            if (string.Equals(candidate.name, shaderName, StringComparison.Ordinal))
            {
                return candidate;
            }

            return null;
        }

        private static MaterialTarget ResolveMaterialTarget(
            string rendererPath,
            string rendererComponentId,
            string materialAssetPath,
            int slotIndex)
        {
            if (!string.IsNullOrWhiteSpace(materialAssetPath))
            {
                var materialAsset = AssetDatabase.LoadAssetAtPath<Material>(materialAssetPath);
                if (materialAsset == null)
                {
                    throw new InvalidOperationException("Material asset was not found.");
                }

                return new MaterialTarget
                {
                    material = materialAsset,
                    rendererPath = string.Empty,
                    rendererScenePath = string.Empty,
                    rendererSceneGuid = string.Empty,
                    rendererSceneHandle = -1,
                    rendererComponentId = string.Empty,
                    rendererComponentType = string.Empty,
                    rendererComponentIndex = -1,
                    slotIndex = -1
                };
            }

            if (string.IsNullOrWhiteSpace(rendererPath))
            {
                throw new InvalidOperationException("rendererPath or materialAssetPath is required.");
            }

            if (slotIndex < 0)
            {
                throw new InvalidOperationException("slotIndex must be zero or greater.");
            }

            var normalizedRendererPath = NormalizeScenePath(rendererPath);
            var matchingRenderers = Resources.FindObjectsOfTypeAll<Renderer>()
                .Where(IsSceneObject)
                .Where(item =>
                {
                    var path = NormalizeScenePath(GetTransformPath(item.transform));
                    return string.Equals(path, normalizedRendererPath, StringComparison.OrdinalIgnoreCase)
                        || path.EndsWith("/" + normalizedRendererPath, StringComparison.OrdinalIgnoreCase);
                })
                .Select(RendererComponentIdentity.Create)
                .Where(item => string.IsNullOrWhiteSpace(rendererComponentId)
                    || string.Equals(item.componentId, rendererComponentId, StringComparison.OrdinalIgnoreCase))
                .Take(2)
                .ToArray();
            if (matchingRenderers.Length == 0)
            {
                throw new InvalidOperationException("Renderer was not found.");
            }

            if (matchingRenderers.Length > 1)
            {
                throw new InvalidOperationException("Renderer path is ambiguous; provide a renderer component identifier from the material inventory.");
            }

            var rendererIdentity = matchingRenderers[0];
            var renderer = rendererIdentity.renderer;

            var materials = renderer.sharedMaterials ?? Array.Empty<Material>();
            if (slotIndex >= materials.Length)
            {
                throw new InvalidOperationException("Material slot is out of range.");
            }

            var material = materials[slotIndex];
            if (material == null)
            {
                throw new InvalidOperationException("Material slot is empty.");
            }

            return new MaterialTarget
            {
                material = material,
                rendererPath = rendererIdentity.rendererPath,
                rendererScenePath = rendererIdentity.scenePath,
                rendererSceneGuid = rendererIdentity.sceneGuid,
                rendererSceneHandle = rendererIdentity.sceneHandle,
                rendererComponentId = rendererIdentity.componentId,
                rendererComponentType = rendererIdentity.componentType,
                rendererComponentIndex = rendererIdentity.componentIndex,
                slotIndex = slotIndex
            };
        }

        internal static MaterialAssetEvidence InspectWritableMaterialAsset(Material material, bool includeFileDigest = true)
        {
            var normalizedPath = (AssetDatabase.GetAssetPath(material) ?? string.Empty).Replace("\\", "/").Trim();
            if (!AssetDatabase.Contains(material)
                || !AssetDatabase.IsMainAsset(material)
                || !normalizedPath.StartsWith("Assets/", StringComparison.OrdinalIgnoreCase)
                || !normalizedPath.EndsWith(".mat", StringComparison.OrdinalIgnoreCase))
            {
                throw new InvalidOperationException("Material target must be a persistent project .mat asset under Assets/.");
            }

            if (!AssetDatabase.IsOpenForEdit(material, StatusQueryOptions.UseCachedIfPossible))
            {
                throw new InvalidOperationException("Material target is not writable.");
            }
            if (EditorUtility.IsDirty(material))
            {
                throw new InvalidOperationException("Material target has unsaved changes and cannot be safely previewed.");
            }

            var projectRoot = Path.GetFullPath(Path.Combine(Application.dataPath, ".."));
            var assetsRoot = Path.GetFullPath(Application.dataPath);
            var filePath = Path.GetFullPath(
                Path.Combine(projectRoot, normalizedPath.Replace('/', Path.DirectorySeparatorChar))
            );
            var assetsPrefix = assetsRoot.TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar)
                + Path.DirectorySeparatorChar;
            if (!filePath.StartsWith(assetsPrefix, StringComparison.OrdinalIgnoreCase))
            {
                throw new InvalidOperationException("Material file resolved outside the project Assets directory.");
            }

            EnsureNoReparseBoundary(assetsRoot, filePath);
            if (!File.Exists(filePath))
            {
                throw new InvalidOperationException("Material file does not exist on disk.");
            }
            var fileAttributes = File.GetAttributes(filePath);
            if ((fileAttributes & (FileAttributes.ReadOnly | FileAttributes.ReparsePoint)) != 0)
            {
                throw new InvalidOperationException("Material file is read-only or crosses a reparse boundary.");
            }

            var assetGuid = NormalizeHex(AssetDatabase.AssetPathToGUID(normalizedPath), 32, allowEmpty: false);
            return new MaterialAssetEvidence
            {
                assetPath = normalizedPath,
                assetGuid = assetGuid,
                filePath = filePath,
                fileDigest = includeFileDigest ? ComputeFileSha256(filePath) : string.Empty
            };
        }

        internal static void EnsureNoReparseBoundary(string assetsRoot, string filePath)
        {
            var rootAttributes = File.GetAttributes(assetsRoot);
            if ((rootAttributes & FileAttributes.ReparsePoint) != 0)
            {
                throw new InvalidOperationException("Project Assets directory cannot be a reparse point.");
            }

            var current = new DirectoryInfo(Path.GetDirectoryName(filePath) ?? string.Empty);
            var root = new DirectoryInfo(assetsRoot);
            while (current != null)
            {
                if ((current.Attributes & FileAttributes.ReparsePoint) != 0)
                {
                    throw new InvalidOperationException("Material path crosses a reparse boundary.");
                }
                if (string.Equals(current.FullName, root.FullName, StringComparison.OrdinalIgnoreCase))
                {
                    return;
                }
                current = current.Parent;
            }

            throw new InvalidOperationException("Material path did not resolve below the project Assets directory.");
        }

        internal static string ComputeFileSha256(string filePath)
        {
            using (var sha256 = SHA256.Create())
            using (var stream = new FileStream(filePath, FileMode.Open, FileAccess.Read, FileShare.Read))
            {
                return BitConverter.ToString(sha256.ComputeHash(stream)).Replace("-", string.Empty).ToLowerInvariant();
            }
        }

        internal sealed class BatchSharedMaterialImpact
        {
            internal readonly Dictionary<string, Material> Materials = new Dictionary<string, Material>(StringComparer.OrdinalIgnoreCase);
            internal readonly Dictionary<string, MaterialAssetEvidence> Evidence = new Dictionary<string, MaterialAssetEvidence>(StringComparer.OrdinalIgnoreCase);
            internal Dictionary<string, SharedMaterialImpactResult> Impacts;
        }

        internal static BatchSharedMaterialImpact BuildBatchSharedMaterialImpact(JArray rows)
        {
            var context = new BatchSharedMaterialImpact();
            var guids = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            foreach (var row in rows)
            {
                var path = NormalizeOptionalAssetPath(row["materialAssetPath"].Value<string>(), false);
                var material = AssetDatabase.LoadAssetAtPath<Material>(path);
                if (material == null) throw new InvalidOperationException("Batch impact target material is missing.");
                var evidence = InspectWritableMaterialAsset(material);
                if (context.Materials.ContainsKey(evidence.assetPath) || !guids.Add(evidence.assetGuid))
                    throw new InvalidOperationException("Batch impact requires distinct persistent material identities.");
                context.Materials.Add(evidence.assetPath, material);
                context.Evidence.Add(evidence.assetPath, evidence);
            }
            context.Impacts = CollectSharedMaterialImpacts(context.Materials);
            return context;
        }

        internal static SharedMaterialImpactResult ResolveSharedMaterialImpact(Material material, MaterialAssetEvidence evidence, BatchSharedMaterialImpact context)
        {
            if (context == null) return BuildSharedMaterialImpact(material, evidence.assetPath);
            if (!context.Materials.TryGetValue(evidence.assetPath, out var expectedMaterial)
                || expectedMaterial != material
                || !context.Evidence.TryGetValue(evidence.assetPath, out var expected)
                || !string.Equals(expected.assetGuid, evidence.assetGuid, StringComparison.OrdinalIgnoreCase)
                || !string.Equals(expected.fileDigest, evidence.fileDigest, StringComparison.Ordinal))
                throw new InvalidOperationException("Batch material identity changed during shared-impact inspection.");
            return context.Impacts[evidence.assetPath];
        }

        private static SharedMaterialImpactResult BuildSharedMaterialImpact(Material material, string materialAssetPath)
        {
            return CollectSharedMaterialImpacts(new Dictionary<string, Material>(StringComparer.OrdinalIgnoreCase)
                { [materialAssetPath] = material })[materialAssetPath];
        }

        private static Dictionary<string, SharedMaterialImpactResult> CollectSharedMaterialImpacts(IReadOnlyDictionary<string, Material> targets)
        {
            var slots = targets.Keys.ToDictionary(path => path, path => new List<RendererSlotImpact>(), StringComparer.OrdinalIgnoreCase);
            var assets = targets.Keys.ToDictionary(path => path, path => new List<string>(), StringComparer.OrdinalIgnoreCase);
            var materialPaths = targets.ToDictionary(pair => pair.Value, pair => pair.Key);
            foreach (var renderer in Resources.FindObjectsOfTypeAll<Renderer>().Where(IsSceneObject))
            {
                var rendererIdentity = RendererComponentIdentity.Create(renderer);
                var materials = renderer.sharedMaterials ?? Array.Empty<Material>();
                for (var index = 0; index < materials.Length; index++)
                {
                    if (materials[index] == null || !materialPaths.TryGetValue(materials[index], out var path)) continue;
                    var loadedRendererSlots = slots[path];
                    loadedRendererSlots.Add(new RendererSlotImpact
                    {
                        scenePath = rendererIdentity.scenePath,
                        sceneGuid = rendererIdentity.sceneGuid,
                        sceneHandle = rendererIdentity.sceneHandle,
                        rendererPath = rendererIdentity.rendererPath,
                        rendererComponentId = rendererIdentity.componentId,
                        rendererComponentType = rendererIdentity.componentType,
                        rendererComponentIndex = rendererIdentity.componentIndex,
                        slotIndex = index
                    });
                    if (loadedRendererSlots.Count > MaxDependencyCandidates)
                        throw new InvalidOperationException("Shared material impact scan exceeded its bounded loaded-renderer limit.");
                }
            }
            var dependencyCandidates = AssetDatabase.FindAssets("t:Prefab", new[] { "Assets" })
                .Concat(AssetDatabase.FindAssets("t:Scene", new[] { "Assets" }))
                .Select(AssetDatabase.GUIDToAssetPath)
                .Where(path => !string.IsNullOrWhiteSpace(path))
                .Distinct(StringComparer.Ordinal)
                .OrderBy(path => path, StringComparer.Ordinal)
                .ToArray();
            if (dependencyCandidates.Length > MaxDependencyCandidates)
                throw new InvalidOperationException("Shared material impact scan exceeded its bounded project-asset limit.");
            foreach (var candidatePath in dependencyCandidates)
            {
                var dependencies = AssetDatabase.GetDependencies(candidatePath, true);
                foreach (var path in dependencies.Distinct(StringComparer.OrdinalIgnoreCase))
                {
                    if (path != null && assets.TryGetValue(path, out var dependentAssets)) dependentAssets.Add(candidatePath);
                }
            }
            return targets.Keys.ToDictionary(path => path,
                path => FinalizeSharedMaterialImpact(slots[path], assets[path], dependencyCandidates.Length), StringComparer.OrdinalIgnoreCase);
        }

        private static SharedMaterialImpactResult FinalizeSharedMaterialImpact(List<RendererSlotImpact> loadedRendererSlots, List<string> dependentAssets, int candidateCount)
        {
            loadedRendererSlots = loadedRendererSlots
                .OrderBy(item => item.scenePath, StringComparer.Ordinal)
                .ThenBy(item => item.sceneHandle)
                .ThenBy(item => item.rendererPath, StringComparer.Ordinal)
                .ThenBy(item => item.rendererComponentType, StringComparer.Ordinal)
                .ThenBy(item => item.rendererComponentIndex)
                .ThenBy(item => item.rendererComponentId, StringComparer.Ordinal)
                .ThenBy(item => item.slotIndex)
                .ToList();

            var listsTruncated = loadedRendererSlots.Count > MaxImpactItems || dependentAssets.Count > MaxImpactItems;
            var impact = new SharedMaterialImpact
            {
                scope = "loaded_scene_renderers_and_project_scene_prefab_dependencies",
                dependencyCandidateCount = candidateCount,
                dependencyQueryCount = candidateCount,
                loadedRendererSlotCount = loadedRendererSlots.Count,
                loadedRendererSlots = loadedRendererSlots.Take(MaxImpactItems).ToArray(),
                dependentAssetCount = dependentAssets.Count,
                dependentAssets = dependentAssets.Take(MaxImpactItems).ToArray(),
                listsTruncated = listsTruncated
            };
            var displayDigest = ComputeImpactPartitionDigest(
                "display",
                impact.scope,
                impact.dependencyCandidateCount,
                impact.loadedRendererSlotCount,
                impact.loadedRendererSlots,
                impact.dependentAssetCount,
                impact.dependentAssets,
                listsTruncated
            );
            var tailDigest = ComputeImpactPartitionDigest(
                "tail",
                impact.scope,
                impact.dependencyCandidateCount,
                impact.loadedRendererSlotCount,
                loadedRendererSlots.Skip(MaxImpactItems).ToArray(),
                impact.dependentAssetCount,
                dependentAssets.Skip(MaxImpactItems).ToArray(),
                listsTruncated
            );
            return new SharedMaterialImpactResult
            {
                impact = impact,
                digest = ComputeImpactCommitment(
                    impact.scope,
                    impact.dependencyCandidateCount,
                    impact.loadedRendererSlotCount,
                    impact.dependentAssetCount,
                    listsTruncated,
                    displayDigest,
                    tailDigest
                ),
                displayDigest = displayDigest,
                tailDigest = tailDigest
            };
        }

        private static string ComputeImpactPartitionDigest(
            string partition,
            string scope,
            int dependencyCandidateCount,
            int loadedRendererSlotCount,
            IReadOnlyList<RendererSlotImpact> loadedRendererSlots,
            int dependentAssetCount,
            IReadOnlyList<string> dependentAssets,
            bool listsTruncated)
        {
            var value = new StringBuilder();
            AppendDigestField(value, "vrcforge.material_shader_impact.v2");
            AppendDigestField(value, partition);
            AppendDigestField(value, scope);
            AppendDigestField(value, dependencyCandidateCount.ToString(CultureInfo.InvariantCulture));
            AppendDigestField(value, loadedRendererSlotCount.ToString(CultureInfo.InvariantCulture));
            foreach (var slot in loadedRendererSlots)
            {
                AppendDigestField(value, slot.scenePath);
                AppendDigestField(value, slot.sceneGuid);
                AppendDigestField(value, slot.sceneHandle.ToString(CultureInfo.InvariantCulture));
                AppendDigestField(value, slot.rendererPath);
                AppendDigestField(value, slot.rendererComponentId);
                AppendDigestField(value, slot.rendererComponentType);
                AppendDigestField(value, slot.rendererComponentIndex.ToString(CultureInfo.InvariantCulture));
                AppendDigestField(value, slot.slotIndex.ToString(CultureInfo.InvariantCulture));
            }
            AppendDigestField(value, dependentAssetCount.ToString(CultureInfo.InvariantCulture));
            foreach (var path in dependentAssets)
            {
                AppendDigestField(value, path);
            }
            AppendDigestField(value, listsTruncated ? "true" : "false");

            using (var sha256 = SHA256.Create())
            {
                var digest = sha256.ComputeHash(Encoding.UTF8.GetBytes(value.ToString()));
                return BitConverter.ToString(digest).Replace("-", string.Empty).ToLowerInvariant();
            }
        }

        private static string ComputeImpactCommitment(
            string scope,
            int dependencyCandidateCount,
            int loadedRendererSlotCount,
            int dependentAssetCount,
            bool listsTruncated,
            string displayDigest,
            string tailDigest)
        {
            var value = new StringBuilder();
            AppendDigestField(value, "vrcforge.material_shader_impact.v2");
            AppendDigestField(value, "full");
            AppendDigestField(value, scope);
            AppendDigestField(value, dependencyCandidateCount.ToString(CultureInfo.InvariantCulture));
            AppendDigestField(value, loadedRendererSlotCount.ToString(CultureInfo.InvariantCulture));
            AppendDigestField(value, dependentAssetCount.ToString(CultureInfo.InvariantCulture));
            AppendDigestField(value, listsTruncated ? "true" : "false");
            AppendDigestField(value, displayDigest);
            AppendDigestField(value, tailDigest);
            using (var sha256 = SHA256.Create())
            {
                var digest = sha256.ComputeHash(Encoding.UTF8.GetBytes(value.ToString()));
                return BitConverter.ToString(digest).Replace("-", string.Empty).ToLowerInvariant();
            }
        }

        private static void AppendDigestField(StringBuilder target, string value)
        {
            var safeValue = value ?? string.Empty;
            target.Append(safeValue.Length).Append(':').Append(safeValue);
        }

        internal static string NormalizeHex(string value, int expectedLength, bool allowEmpty)
        {
            var normalized = (value ?? string.Empty).Trim().ToLowerInvariant();
            if (allowEmpty && string.IsNullOrWhiteSpace(normalized))
            {
                return string.Empty;
            }
            if (normalized.Length != expectedLength || normalized.Any(character => !Uri.IsHexDigit(character)))
            {
                throw new InvalidOperationException("Verification identifier is invalid.");
            }
            return normalized;
        }

        internal static string NormalizeOptionalAssetPath(string value, bool allowPackages)
        {
            var normalized = (value ?? string.Empty).Replace("\\", "/").Trim();
            if (string.IsNullOrWhiteSpace(normalized))
            {
                return string.Empty;
            }

            var allowedRoot = normalized.StartsWith("Assets/", StringComparison.OrdinalIgnoreCase)
                || (allowPackages && normalized.StartsWith("Packages/", StringComparison.OrdinalIgnoreCase));
            if (normalized.StartsWith("/", StringComparison.Ordinal)
                || normalized.EndsWith("/", StringComparison.Ordinal)
                || !allowedRoot
                || normalized.Split('/').Any(part => part == "." || part == ".." || string.IsNullOrWhiteSpace(part)))
            {
                throw new InvalidOperationException("Asset path is outside the allowed project roots.");
            }

            return normalized;
        }

        internal static string NormalizeResolvedShaderAssetPath(string value)
        {
            var normalized = (value ?? string.Empty).Replace("\\", "/").Trim();
            if (string.IsNullOrWhiteSpace(normalized)
                || string.Equals(normalized, "Resources/unity_builtin_extra", StringComparison.Ordinal)
                || string.Equals(normalized, "Library/unity default resources", StringComparison.Ordinal))
            {
                return string.Empty;
            }
            return NormalizeOptionalAssetPath(normalized, allowPackages: true);
        }

        internal static bool MatchesCurrentProject(string expectedProjectPath)
        {
            if (string.IsNullOrWhiteSpace(expectedProjectPath) || !Path.IsPathRooted(expectedProjectPath))
            {
                return false;
            }
            var expected = Path.GetFullPath(expectedProjectPath)
                .TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar);
            var current = Path.GetFullPath(Path.Combine(Application.dataPath, ".."))
                .TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar);
            var comparison = Application.platform == RuntimePlatform.WindowsEditor
                ? StringComparison.OrdinalIgnoreCase
                : StringComparison.Ordinal;
            return string.Equals(expected, current, comparison);
        }

        private static bool IsSceneObject(Component component)
        {
            return component != null
                && component.gameObject.scene.IsValid()
                && component.gameObject.scene.isLoaded
                && !EditorUtility.IsPersistent(component);
        }

        private static string GetTransformPath(Transform transform)
        {
            if (transform == null)
            {
                return string.Empty;
            }

            var current = transform;
            var path = current.name;
            while (current.parent != null)
            {
                current = current.parent;
                path = current.name + "/" + path;
            }

            return path;
        }

        private static string NormalizeScenePath(string value)
        {
            return (value ?? string.Empty).Replace("\\", "/").Trim().Trim('/');
        }

        private sealed class MaterialTarget
        {
            public Material material;
            public string rendererPath = string.Empty;
            public string rendererScenePath = string.Empty;
            public string rendererSceneGuid = string.Empty;
            public int rendererSceneHandle = -1;
            public string rendererComponentId = string.Empty;
            public string rendererComponentType = string.Empty;
            public int rendererComponentIndex = -1;
            public int slotIndex;
        }

        internal sealed class MaterialAssetEvidence
        {
            public string assetPath = string.Empty;
            public string assetGuid = string.Empty;
            public string filePath = string.Empty;
            public string fileDigest = string.Empty;
        }

        internal sealed class RendererSlotImpact
        {
            public string scenePath = string.Empty;
            public string sceneGuid = string.Empty;
            public int sceneHandle;
            public string rendererPath = string.Empty;
            public string rendererComponentId = string.Empty;
            public string rendererComponentType = string.Empty;
            public int rendererComponentIndex;
            public int slotIndex;
        }

        internal sealed class SharedMaterialImpact
        {
            public string scope = string.Empty;
            public int dependencyCandidateCount;
            public int dependencyQueryCount;
            public int loadedRendererSlotCount;
            public RendererSlotImpact[] loadedRendererSlots = Array.Empty<RendererSlotImpact>();
            public int dependentAssetCount;
            public string[] dependentAssets = Array.Empty<string>();
            public bool listsTruncated;
        }

        internal sealed class SharedMaterialImpactResult
        {
            public SharedMaterialImpact impact = new SharedMaterialImpact();
            public string digest = string.Empty;
            public string displayDigest = string.Empty;
            public string tailDigest = string.Empty;
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_set_material_texture",
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Preview or assign an existing project Texture2D, optionally its textureScale/textureOffset, to exact persistent Material texture properties. When to use: verified Assets materials and shader texture properties, with optional finite x/y UV transforms. When NOT to use: do not edit pixels, shader vectors, mix batch and single selectors, create assets, or change a shader. Batches support 1..128 assignments with one checkpoint; single transforms use the same one-row batch receipt."
    )]
    public static class MaterialTextureTool
    {
        private const string ResultSchema = "vrcforge.material_texture_assignment.v1";
        public sealed class Parameters
        {
            [VRCForgeInput("Optional 1..128 asset texture assignments, exclusive with single fields; maximum sealed payload 512 KiB.", IsRequired = false)] public object[] assignments { get; set; }
            [VRCForgeInput("Full sealed batch preview plan.", IsRequired = false)] public object expectedBatchPlan { get; set; }
            [VRCForgeInput("Exact persistent Assets/... .mat material asset.", IsRequired = false)]
            public string materialAssetPath { get; set; } = string.Empty;
            [VRCForgeInput("Exact Texture property exposed by the installed shader on this material.", IsRequired = false)]
            public string propertyName { get; set; } = string.Empty;
            [VRCForgeInput("Exact existing Assets/... Texture2D source asset.", IsRequired = false)]
            public string textureAssetPath { get; set; } = string.Empty;
            [VRCForgeInput("Optional texture tiling object with exactly finite float32 x/y. Omitted preserves scale. Single transform requests use a one-row batch receipt and expectedBatchPlan.", IsRequired = false)]
            public object textureScale { get; set; }
            [VRCForgeInput("Optional texture offset object with exactly finite float32 x/y. Omitted preserves offset. Single transform requests use a one-row batch receipt and expectedBatchPlan.", IsRequired = false)]
            public object textureOffset { get; set; }
            [VRCForgeInput("Exact active Unity project root.", IsRequired = false)]
            public string expectedProjectPath { get; set; } = string.Empty;
            [VRCForgeInput("Return a strictly non-mutating assignment preview.", IsRequired = false)]
            public bool? preview { get; set; } = false;
            [VRCForgeInput("Persist the exact material asset during apply.", IsRequired = false)]
            public bool? saveAssets { get; set; } = true;
            [VRCForgeInput("Material asset GUID frozen by preview.", IsRequired = false)]
            public string expectedMaterialAssetGuid { get; set; } = string.Empty;
            [VRCForgeInput("Material file SHA-256 frozen by preview.", IsRequired = false)]
            public string expectedMaterialFileDigest { get; set; } = string.Empty;
            [VRCForgeInput("Current texture asset path frozen by preview.", IsRequired = false)]
            public string expectedBeforeTextureAssetPath { get; set; } = string.Empty;
            [VRCForgeInput("Current texture asset GUID frozen by preview.", IsRequired = false)]
            public string expectedBeforeTextureAssetGuid { get; set; } = string.Empty;
            [VRCForgeInput("Target Texture2D asset GUID frozen by preview.", IsRequired = false)]
            public string expectedTextureAssetGuid { get; set; } = string.Empty;
            [VRCForgeInput("Target Texture2D local file ID frozen by preview.", IsRequired = false)]
            public long? expectedTextureLocalId { get; set; }
        }

        public static object HandleCommand(JObject @params)
        {
            if (@params != null && (@params["assignments"] != null || @params.Property("textureScale") != null || @params.Property("textureOffset") != null)) return UnityMaterialTextureBatch.HandleCommand(@params);
            Material material = null;
            MaterialShaderTool.MaterialAssetEvidence evidence = null;
            Texture beforeTexture = null;
            var propertyName = string.Empty;
            byte[] beforeBytes = null;
            var undoGroup = -1;
            var mutationStarted = false;
            var failurePhase = "pre_mutation_validation";
            try
            {
                var materialAssetPath = MaterialShaderTool.NormalizeOptionalAssetPath(
                    @params?["materialAssetPath"]?.ToString(), allowPackages: false);
                propertyName = (@params?["propertyName"]?.ToString() ?? string.Empty).Trim();
                var textureAssetPath = MaterialShaderTool.NormalizeOptionalAssetPath(
                    @params?["textureAssetPath"]?.ToString(), allowPackages: false);
                var expectedProjectPath = (@params?["expectedProjectPath"]?.ToString() ?? string.Empty).Trim();
                var preview = @params?["preview"]?.Value<bool?>() ?? false;
                var saveAssets = @params?["saveAssets"]?.Value<bool?>() ?? true;
                if (!MaterialShaderTool.MatchesCurrentProject(expectedProjectPath))
                {
                    throw new InvalidOperationException("The selected Unity project does not match the active Editor.");
                }
                if (string.IsNullOrWhiteSpace(propertyName))
                {
                    throw new InvalidOperationException("An exact material texture property name is required.");
                }
                if (string.IsNullOrEmpty(materialAssetPath) || string.IsNullOrEmpty(textureAssetPath))
                {
                    throw new InvalidOperationException("An exact persistent material and existing Texture2D are required.");
                }

                material = AssetDatabase.LoadAssetAtPath<Material>(materialAssetPath);
                if (material == null)
                {
                    throw new InvalidOperationException("The requested persistent material asset does not exist.");
                }
                if (!material.HasProperty(propertyName)
                    || !material.GetTexturePropertyNames().Contains(propertyName, StringComparer.Ordinal))
                {
                    throw new InvalidOperationException("The material does not expose the requested texture property.");
                }
                evidence = MaterialShaderTool.InspectWritableMaterialAsset(material);
                if (!string.Equals(evidence.assetPath, materialAssetPath, StringComparison.Ordinal))
                {
                    throw new InvalidOperationException("The resolved material asset does not match the requested path.");
                }

                var (texture, textureGuid, textureLocalId) = ResolveTextureSource(textureAssetPath);
                if (!AssetDatabase.IsMainAsset(texture))
                    throw new InvalidOperationException("The requested source must be a main Texture2D asset.");
                beforeTexture = material.GetTexture(propertyName);
                var beforeTexturePath = beforeTexture != null
                    ? (AssetDatabase.GetAssetPath(beforeTexture) ?? string.Empty)
                    : string.Empty;
                var beforeTextureGuid = string.IsNullOrEmpty(beforeTexturePath)
                    ? string.Empty
                    : MaterialShaderTool.NormalizeHex(
                        AssetDatabase.AssetPathToGUID(beforeTexturePath), 32, allowEmpty: false);

                if (!preview)
                {
                    if (!saveAssets)
                    {
                        throw new InvalidOperationException("saveAssets must be true for material texture apply.");
                    }
                    if (!string.Equals(
                            MaterialShaderTool.NormalizeHex(@params?["expectedMaterialAssetGuid"]?.ToString(), 32, allowEmpty: false),
                            evidence.assetGuid, StringComparison.OrdinalIgnoreCase)
                        || !string.Equals(
                            MaterialShaderTool.NormalizeHex(@params?["expectedMaterialFileDigest"]?.ToString(), 64, allowEmpty: false),
                            evidence.fileDigest, StringComparison.OrdinalIgnoreCase)
                        || !string.Equals(
                            (@params?["expectedBeforeTextureAssetPath"]?.ToString() ?? string.Empty).Trim(),
                            beforeTexturePath, StringComparison.Ordinal)
                        || !string.Equals(
                            (@params?["expectedBeforeTextureAssetGuid"]?.ToString() ?? string.Empty).Trim(),
                            beforeTextureGuid, StringComparison.OrdinalIgnoreCase)
                        || !string.Equals(
                            MaterialShaderTool.NormalizeHex(@params?["expectedTextureAssetGuid"]?.ToString(), 32, allowEmpty: false),
                            textureGuid, StringComparison.OrdinalIgnoreCase)
                        || @params?["expectedTextureLocalId"]?.Value<long>() != textureLocalId)
                    {
                        throw new InvalidOperationException("The material or texture no longer matches its verified preview.");
                    }
                }

                var wouldChange = beforeTexture != texture;
                var changed = false;
                var persistedReadback = false;
                var materialFileDigestAfter = evidence.fileDigest;
                if (!preview && wouldChange)
                {
                    failurePhase = "capture_pre_mutation_state";
                    beforeBytes = File.ReadAllBytes(evidence.filePath);
                    undoGroup = Undo.GetCurrentGroup();
                    Undo.RegisterCompleteObjectUndo(material, "Assign VRCForge material texture");
                    mutationStarted = true;
                    failurePhase = "assign_material_texture";
                    material.SetTexture(propertyName, texture);
                    EditorUtility.SetDirty(material);
                    failurePhase = "save_material_asset";
                    AssetDatabase.SaveAssetIfDirty(material);
                    AssetDatabase.ImportAsset(
                        materialAssetPath,
                        ImportAssetOptions.ForceSynchronousImport | ImportAssetOptions.ForceUpdate);
                    failurePhase = "persisted_material_readback";
                    var persisted = AssetDatabase.LoadAssetAtPath<Material>(materialAssetPath);
                    var persistedTexture = persisted != null ? persisted.GetTexture(propertyName) : null;
                    if (persistedTexture != texture
                        || !string.Equals(AssetDatabase.GetAssetPath(persistedTexture), textureAssetPath, StringComparison.Ordinal)
                        || !AssetDatabase.TryGetGUIDAndLocalFileIdentifier(persistedTexture, out string persistedGuid, out long persistedLocalId)
                        || persistedGuid != textureGuid || persistedLocalId != textureLocalId)
                    {
                        throw new InvalidOperationException("Material texture persisted readback did not match its approved target.");
                    }
                    materialFileDigestAfter = MaterialShaderTool.ComputeFileSha256(evidence.filePath);
                    if (string.Equals(materialFileDigestAfter, evidence.fileDigest, StringComparison.OrdinalIgnoreCase))
                    {
                        throw new InvalidOperationException("Material texture assignment did not persist changed material bytes.");
                    }
                    Undo.CollapseUndoOperations(undoGroup);
                    changed = true;
                    persistedReadback = true;
                }
                else if (!preview)
                {
                    persistedReadback = true;
                }

                return VRCForgeToolResult.Completed(
                    preview ? "Material texture preview completed." : "Material texture assignment applied.",
                    new
                    {
                        schema = ResultSchema,
                        ok = true,
                        preview,
                        verified = true,
                        changed,
                        wouldChange,
                        saved = changed,
                        persistedReadback,
                        projectPath = Path.GetFullPath(Path.Combine(Application.dataPath, "..")),
                        materialAssetPath,
                        materialAssetGuid = evidence.assetGuid,
                        materialFileDigestBefore = evidence.fileDigest,
                        materialFileDigestAfter,
                        propertyName,
                        beforeTextureAssetPath = beforeTexturePath,
                        beforeTextureAssetGuid = beforeTextureGuid,
                        textureAssetPath,
                        textureAssetGuid = textureGuid,
                        textureLocalId,
                        afterTextureAssetPath = textureAssetPath,
                        afterTextureAssetGuid = textureGuid,
                        mutationStarted,
                        committed = !preview,
                        commitState = preview ? "not_started" : changed ? "committed" : "no_change",
                        checkpointRecoveryRequired = false
                    });
            }
            catch (Exception exception)
            {
                if (!mutationStarted)
                {
                    return VRCForgeToolResult.RejectedBeforeMutation("material_texture_rejected",
                        exception.Message,
                        "unity_core_tool",
                        failurePhase,
                        false,
                        exception: exception);
                }
                var restored = RestoreTexturePreState(
                    material,
                    evidence,
                    propertyName,
                    beforeTexture,
                    beforeBytes,
                    undoGroup);
                return VRCForgeToolResult.FailedWithException("material_texture_failed_after_mutation",
                    exception.Message,
                    exception,
                    new
                    {
                        failureLayer = "unity_core_tool",
                        failurePhase,
                        toolRoutingStarted = true,
                        mutationStarted = true,
                        committed = false,
                        commitState = restored ? "rolled_back" : "unknown",
                        commitStateKnown = restored,
                        retryable = false,
                        checkpointRecoveryRequired = !restored,
                        restored,
                        materialAssetPath = evidence != null ? evidence.assetPath : string.Empty
                    });
            }
        }

        internal static (Texture2D texture, string guid, long localId) ResolveTextureSource(string assetPath)
        {
            ResolveTextureFilePath(assetPath);
            var texture = AssetDatabase.LoadAssetAtPath<Texture2D>(assetPath);
            if (texture == null || AssetDatabase.GetAssetPath(texture) != assetPath
                || !AssetDatabase.TryGetGUIDAndLocalFileIdentifier(texture, out string guid, out long localId)
                || string.IsNullOrEmpty(guid) || localId == 0)
                throw new InvalidOperationException("The requested source must be one existing project Texture2D with a stable identity.");
            return (texture, guid.ToLowerInvariant(), localId);
        }

        private static void ResolveTextureFilePath(string textureAssetPath)
        {
            var projectRoot = Path.GetFullPath(Path.Combine(Application.dataPath, ".."));
            var assetsRoot = Path.GetFullPath(Application.dataPath);
            var filePath = Path.GetFullPath(
                Path.Combine(projectRoot, textureAssetPath.Replace('/', Path.DirectorySeparatorChar)));
            var prefix = assetsRoot.TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar)
                + Path.DirectorySeparatorChar;
            if (!filePath.StartsWith(prefix, StringComparison.OrdinalIgnoreCase))
            {
                throw new InvalidOperationException("Texture source resolved outside the project Assets directory.");
            }
            MaterialShaderTool.EnsureNoReparseBoundary(assetsRoot, filePath);
            if (!File.Exists(filePath) || (File.GetAttributes(filePath) & FileAttributes.ReparsePoint) != 0)
            {
                throw new InvalidOperationException("Texture source is missing or crosses a reparse boundary.");
            }
        }

        private static bool RestoreTexturePreState(
            Material material,
            MaterialShaderTool.MaterialAssetEvidence evidence,
            string propertyName,
            Texture expectedBeforeTexture,
            byte[] originalBytes,
            int undoGroup)
        {
            try
            {
                Undo.RevertAllDownToGroup(undoGroup);
            }
            catch
            {
                // Exact material bytes and reimport below remain authoritative.
            }
            if (material == null || evidence == null || originalBytes == null)
            {
                return false;
            }
            var tempPath = evidence.filePath + ".vrcforge-restore-" + Guid.NewGuid().ToString("N") + ".tmp";
            try
            {
                File.WriteAllBytes(tempPath, originalBytes);
                File.Replace(tempPath, evidence.filePath, null);
                AssetDatabase.ImportAsset(
                    evidence.assetPath,
                    ImportAssetOptions.ForceSynchronousImport | ImportAssetOptions.ForceUpdate);
                var restored = AssetDatabase.LoadAssetAtPath<Material>(evidence.assetPath);
                return restored != null
                    && restored.HasProperty(propertyName)
                    && restored.GetTexture(propertyName) == expectedBeforeTexture
                    && string.Equals(
                        MaterialShaderTool.ComputeFileSha256(evidence.filePath),
                        evidence.fileDigest,
                        StringComparison.OrdinalIgnoreCase)
                    && File.ReadAllBytes(evidence.filePath).SequenceEqual(originalBytes);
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
                    // Failure receipts conservatively require checkpoint recovery.
                }
            }
        }
    }
}
