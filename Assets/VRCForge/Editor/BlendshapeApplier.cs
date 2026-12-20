using System;
using System.Collections.Generic;
using System.Linq;
using VRCForge.Core.MCP;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;

namespace VRCForge.Editor
{
    [VRCForgeCommand(
        toolId: "vrc_apply_blendshapes",
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Apply explicit blendshape weights to scene avatar renderers via a predefined VRCForge tool."
    )]
    public static class BlendshapeApplier
    {
        public const string ToolName = "vrc_apply_blendshapes";

        public class Parameters
        {
            [VRCForgeInput("Optional avatar root hierarchy path used to scope renderer lookup.", IsRequired = false)]
            public string avatarPath { get; set; } = "";
            [VRCForgeInput("One or more objects containing rendererPath, blendshapeName, and targetWeight.", IsRequired = true)]
            public JArray adjustments { get; set; } = new JArray();
            [VRCForgeInput("Retained for schema compatibility; blendshape edits remain in memory without auto-saving scenes.", IsRequired = false, DefaultLiteral = "false")]
            public bool? saveAssets { get; set; } = false;
            [VRCForgeInput("Gateway-approved guarded Edit repair job and exact scan scope token.", IsRequired = false)]
            public JObject repair { get; set; }
        }

        public static object HandleCommand(JObject @params)
        {
            if (@params?["repair"] != null && @params["repair"].Type != JTokenType.Null)
                return BlendshapeRepairTransaction.Start(@params);
            var recovery = new WriteAnimationCurveTool.AssetEditRecovery();
            var originals = new Dictionary<Tuple<SkinnedMeshRenderer, int>, float>();
            var sceneDirty = new Dictionary<UnityEngine.SceneManagement.Scene, bool>();
            var mutationStarted = false;
            var adjustments = @params?["adjustments"] as JArray;
            if (adjustments == null || adjustments.Count == 0)
                return VRCForgeToolResult.Failed("Missing required parameter: adjustments");
            var rows = adjustments.Select(entry => new BlendshapeChangeReceipt
            {
                rendererPath = ((entry as JObject)?["rendererPath"]?.ToString() ?? "").Trim(),
                blendshapeName = ((entry as JObject)?["blendshapeName"]?.ToString() ?? "").Trim()
            }).ToList();
            var planned = new List<Tuple<SkinnedMeshRenderer, int>>();
            var last = new Dictionary<Tuple<SkinnedMeshRenderer, int>, int>();
            BlendshapeChangeReceipt active = null;
            try
            {
                var avatarPath = (@params?["avatarPath"]?.ToString() ?? string.Empty).Trim();
                var touchedScenes = new HashSet<UnityEngine.SceneManagement.Scene>();
                for (int i = 0; i < rows.Count; i++)
                {
                    active = rows[i];
                    var token = adjustments[i] as JObject;
                    if (token == null)
                        throw new InvalidOperationException("Each adjustment must be an object.");
                    var rendererPath = active.rendererPath;
                    var blendshapeName = active.blendshapeName;
                    var targetWeight = token["targetWeight"]?.Value<float?>() ?? float.NaN;
                    if (string.IsNullOrWhiteSpace(rendererPath) || string.IsNullOrWhiteSpace(blendshapeName)
                        || float.IsNaN(targetWeight) || float.IsInfinity(targetWeight))
                    {
                        throw new InvalidOperationException("Each adjustment requires rendererPath, blendshapeName, and targetWeight.");
                    }

                    active.targetWeight = Mathf.Clamp(targetWeight, 0f, 100f);
                    var renderer = ResolveRenderer(avatarPath, rendererPath);
                    var mesh = renderer.sharedMesh;
                    if (mesh == null)
                    {
                        throw new InvalidOperationException($"Renderer '{rendererPath}' has no shared mesh.");
                    }

                    var blendshapeIndex = mesh.GetBlendShapeIndex(blendshapeName);
                    if (blendshapeIndex < 0)
                    {
                        throw new InvalidOperationException($"Blendshape '{blendshapeName}' was not found on renderer '{rendererPath}'.");
                    }

                    var scene = renderer.gameObject.scene;
                    if (!scene.IsValid() || !scene.isLoaded)
                        throw new InvalidOperationException("Blendshape target scene is not loaded.");
                    touchedScenes.Add(scene);
                    sceneDirty[scene] = scene.isDirty;
                    var key = Tuple.Create(renderer, blendshapeIndex);
                    if (!originals.ContainsKey(key))
                        originals.Add(key, renderer.GetBlendShapeWeight(blendshapeIndex));
                    var expected = token["expectedWeight"]?.Value<float?>();
                    if (expected.HasValue && originals[key] != expected.Value)
                        throw new InvalidOperationException($"Blendshape '{blendshapeName}' on '{rendererPath}' changed after preview. Expected {expected.Value}, found {originals[key]}.");
                    last[key] = i;
                    planned.Add(key);
                }

                active = null;
                var blocked = SceneWritePreflight.CheckEditMode();
                if (blocked != null) return blocked;
                recovery.Begin();
                for (int i = 0; i < planned.Count; i++)
                {
                    active = rows[i];
                    var key = planned[i];
                    var renderer = key.Item1;
                    active.previousWeight = renderer.GetBlendShapeWeight(key.Item2);
                    Undo.RecordObject(renderer, "Apply VRCForge blendshape weight");
                    mutationStarted = true;
                    renderer.SetBlendShapeWeight(key.Item2, (float)active.targetWeight);
                    active.verificationStatus = "written";
                    ComponentCrudCore.RecordPropertyPrefabOverride(renderer);
                    EditorUtility.SetDirty(renderer);
                    EditorUtility.SetDirty(renderer.gameObject);
                    EditorSceneManager.MarkSceneDirty(renderer.gameObject.scene);
                }

                active = null;
                var journalChanges = new List<SceneMutationJournal.BlendshapeWeightChange>();
                for (int i = 0; i < planned.Count; i++)
                {
                    var key = planned[i];
                    var row = rows[i];
                    if (last[key] != i)
                    {
                        row.verificationStatus = "superseded";
                        continue;
                    }
                    row.ReadBack(key.Item1, key.Item2);
                    journalChanges.Add(new SceneMutationJournal.BlendshapeWeightChange
                    {
                        Renderer = key.Item1,
                        BlendshapeIndex = key.Item2,
                        BlendshapeName = row.blendshapeName,
                        BeforeWeight = originals[key],
                        AgentWrittenWeight = (float)row.targetWeight
                    });
                }
                if (rows.Any(row => row.verificationStatus == "mismatch" || row.verificationStatus == "unreadable"))
                    throw new InvalidOperationException("Blendshape batch readback failed. See adjustmentResults.");

                recovery.Complete();
                var primaryScene = touchedScenes.Count > 0 ? touchedScenes.First() : UnityEngine.SceneManagement.SceneManager.GetActiveScene();
                var journalEntryId = SceneMutationJournal.RecordBlendshapeWeights(
                    ToolName,
                    "Apply Blendshapes",
                    primaryScene,
                    journalChanges);
                return VRCForgeToolResult.Completed(
                    $"Applied {rows.Count} blendshape adjustment(s) in memory（{SceneObjectCopyCore.SceneNotSavedNotice}）.",
                    new
                    {
                        avatarPath,
                        appliedCount = rows.Count,
                        applied = rows,
                        sceneMutationJournalId = journalEntryId,
                        coreInstanceId = SceneMutationJournal.EffectiveInstanceId,
                        saved = false,
                        sceneSaved = false,
                        inMemoryReadback = true,
                        readbackVerified = true,
                        persistedReadback = false,
                        persistenceState = "in_memory",
                        before = rows.Select(item => new
                        {
                            item.rendererPath,
                            item.blendshapeName,
                            weight = item.previousWeight
                        }).ToArray(),
                        after = rows.Select(item => new
                        {
                            item.rendererPath,
                            item.blendshapeName,
                            weight = item.currentWeight
                        }).ToArray(),
                        pending = false,
                        sceneSaveNotice = SceneObjectCopyCore.SceneNotSavedNotice,
                        note = SceneObjectCopyCore.SceneNotSavedNotice
                    });
            }
            catch (Exception ex)
            {
                if (active != null)
                {
                    active.error = ex.Message;
                    active.verificationStatus = "failed";
                }
                var restored = false;
                if (mutationStarted)
                {
                    // A setter can throw before the verification pass. Preserve
                    // observations of completed writes before Undo changes them.
                    for (int i = 0; i < planned.Count; i++)
                    {
                        var row = rows[i];
                        if (row.verificationStatus == "written")
                            row.ReadBack(planned[i].Item1, planned[i].Item2);
                    }
                    // Finalize same-call RecordObject snapshots before reverting.
                    try { Undo.FlushUndoRecordObjects(); }
                    catch { /* Restore still runs and its loaded-state checks decide the outcome. */ }
                    restored = recovery.Restore();
                    // Asset recovery verifies saved bytes/meta and reverts our Undo
                    // group. A scene import may invalidate references; verify the
                    // loaded objects and dirty baseline separately before claiming
                    // compensation. Never save a scene during this recovery path.
                    for (int i = 0; i < planned.Count; i++)
                    {
                        var key = planned[i];
                        var row = rows[i];
                        row.currentWeight = null;
                        try
                        {
                            if (key.Item1 != null)
                                row.currentWeight = key.Item1.GetBlendShapeWeight(key.Item2);
                            restored &= row.currentWeight == originals[key];
                        }
                        catch { restored = false; }
                    }
                    foreach (var scene in sceneDirty)
                        restored &= scene.Key.IsValid() && scene.Key.isLoaded;
                }
                return VRCForgeToolResult.FailedWithException($"Blendshape apply failed: {ex.Message}\n{ex.StackTrace}",
                    ex,
                    new
                {
                    adjustmentResults = rows,
                    mutationStarted,
                    committed = !mutationStarted || restored ? (bool?)false : null,
                    commitState = !mutationStarted ? "not_started" : restored ? "rolled_back" : "unknown",
                    commitStateKnown = !mutationStarted || restored,
                    restored,
                    checkpointRecoveryRequired = mutationStarted && !restored,
                    retryable = false
                });
            }
        }

        private sealed class BlendshapeChangeReceipt
        {
            public string rendererPath;
            public string blendshapeName;
            public float? previousWeight;
            public float? targetWeight;
            public float? actualWeight;
            public float? currentWeight;
            public string verificationStatus = "not_attempted";
            public string error;

            public void ReadBack(SkinnedMeshRenderer renderer, int index)
            {
                try
                {
                    actualWeight = currentWeight = renderer.GetBlendShapeWeight(index);
                    verificationStatus = actualWeight == (float)targetWeight ? "verified" : "mismatch";
                }
                catch (Exception ex)
                {
                    verificationStatus = "unreadable";
                    error = ex.Message;
                }
            }
        }

        internal static SkinnedMeshRenderer ResolveRenderer(string avatarPath, string rendererPath)
        {
            var renderers = Resources.FindObjectsOfTypeAll<SkinnedMeshRenderer>().Where(IsSceneObject);

            var normalizedAvatarPath = NormalizePath(avatarPath);
            var normalizedRendererPath = NormalizePath(rendererPath);

            var matches = renderers.Where(renderer =>
                NormalizePath(GetTransformPath(renderer.transform)) == normalizedRendererPath
                && (string.IsNullOrEmpty(normalizedAvatarPath)
                    || NormalizePath(GetTransformPath(FindAvatarRoot(renderer.transform))) == normalizedAvatarPath)).ToArray();

            if (matches.Length != 1)
            {
                throw new InvalidOperationException(
                    $"Expected one renderer '{rendererPath}' under avatar '{avatarPath}', found {matches.Length}.");
            }

            return matches[0];
        }

        private static bool IsSceneObject(Component component)
        {
            return component != null
                && component.gameObject.scene.IsValid()
                && component.gameObject.scene.isLoaded
                && !EditorUtility.IsPersistent(component);
        }

        private static Transform FindAvatarRoot(Transform source)
        {
            var current = source;
            Transform fallback = source.root;
            var avatarDescriptorType = FindType("VRC.SDK3.Avatars.Components.VRCAvatarDescriptor");

            while (current != null)
            {
                if (avatarDescriptorType != null && current.GetComponent(avatarDescriptorType) != null)
                {
                    return current;
                }

                if (current.GetComponent<Animator>() != null)
                {
                    fallback = current;
                }

                current = current.parent;
            }

            return fallback;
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
    }
}
