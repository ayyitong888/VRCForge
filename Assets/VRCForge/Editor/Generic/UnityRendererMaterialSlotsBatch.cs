using System;
using System.Collections.Generic;
using System.Linq;
using System.Text;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    internal static class UnityRendererMaterialSlotsBatch
    {
        private const string Schema = "vrcforge.renderer_material_slot.v1";
        private const int MaxBytes = 512 * 1024;

        internal static JArray ValidateEnvelope(JObject request)
        {
            var allowed = new HashSet<string>(new[] { "assignments", "expectedProjectPath", "preview", "previewScene", "previewAssignments", "expectedAssetDependencyHashes" }, StringComparer.Ordinal);
            if (request.Properties().Any(p => !allowed.Contains(p.Name))) throw new InvalidOperationException("assignments cannot be combined with single-slot or unknown fields.");
            if (Encoding.UTF8.GetByteCount(request.ToString(Formatting.None)) > MaxBytes) throw new InvalidOperationException("Renderer assignments exceed 512 KiB.");
            var rows = request["assignments"] as JArray;
            if (rows == null || rows.Count < 1 || rows.Count > 256) throw new InvalidOperationException("assignments must contain 1..256 entries.");
            foreach (var token in rows)
            {
                var row = token as JObject;
                if (row == null || row.Properties().Any(p => !new[] { "rendererPath", "rendererComponentId", "slotIndex", "newMaterialAssetPath" }.Contains(p.Name))) throw new InvalidOperationException("Each assignment must contain exact renderer, slot and material fields.");
                Text(row, "rendererPath"); Text(row, "newMaterialAssetPath");
                var id = Text(row, "rendererComponentId");
                if (id.Length != 64 || id.Any(c => !Uri.IsHexDigit(c)) || id != id.ToLowerInvariant()) throw new InvalidOperationException("Each assignment requires an exact rendererComponentId.");
                if (row["slotIndex"]?.Type != JTokenType.Integer || row["slotIndex"].Value<int>() < 0 || row["slotIndex"].Value<int>() > 1024) throw new InvalidOperationException("slotIndex is invalid.");
            }
            return (JArray)rows.DeepClone();
        }

        private static string Text(JObject value, string key)
        {
            if (value[key]?.Type != JTokenType.String || string.IsNullOrWhiteSpace(value[key].Value<string>())) throw new InvalidOperationException(key + " is required.");
            return value[key].Value<string>();
        }

        // Pure final-state planning; does not mutate the observed arrays.
        internal static JArray BuildExpected(JArray beforeRenderers, JArray assignments)
        {
            var after = (JArray)beforeRenderers.DeepClone();
            var seen = new HashSet<string>(StringComparer.Ordinal);
            foreach (JObject row in assignments)
            {
                var id = Text(row, "rendererComponentId");
                var slot = row["slotIndex"].Value<int>();
                if (!seen.Add(id + ":" + slot)) throw new InvalidOperationException("Duplicate renderer/slot assignment.");
                var matches = after.OfType<JObject>().Where(r => r["rendererComponentId"].Value<string>() == id).ToArray();
                if (matches.Length != 1 || matches[0]["rendererPath"].Value<string>() != Text(row, "rendererPath")) throw new InvalidOperationException("Assignment renderer identity is missing or ambiguous.");
                var slots = (JArray)matches[0]["slots"];
                if (slot < 0 || slot >= slots.Count) throw new InvalidOperationException("slotIndex is outside sharedMaterials.");
                var next = row["newMaterial"] as JObject;
                if (next == null) throw new InvalidOperationException("New persistent material evidence is missing.");
                var identity = Text(next, "assetPath") + "|" + Text(next, "assetGuid") + "|" + next["assetLocalId"].Value<long>().ToString(System.Globalization.CultureInfo.InvariantCulture);
                slots[slot] = identity;
            }
            return after;
        }

        internal static void Verify(JToken expected, JToken actual)
        {
            if (!JToken.DeepEquals(expected, actual)) throw new InvalidOperationException("Renderer batch state differs from the sealed plan.");
        }

        private static bool SameMaterial(JToken left, JToken right)
        {
            return (string)(left as JObject)?["assetGuid"] == (string)(right as JObject)?["assetGuid"]
                && (long?)(left as JObject)?["assetLocalId"] == (long?)(right as JObject)?["assetLocalId"];
        }

        private sealed class Plan
        {
            internal SavedSceneSnapshot Scene;
            internal readonly List<RendererMaterialSlotTool.Target> Targets = new List<RendererMaterialSlotTool.Target>();
            internal readonly Dictionary<string, RendererMaterialSlotTool.MaterialEvidence> Materials = new Dictionary<string, RendererMaterialSlotTool.MaterialEvidence>(StringComparer.Ordinal);
            internal readonly HashSet<Material> BeforeMaterials = new HashSet<Material>();
            internal JObject Evidence;
        }

        private static JObject SceneEvidence(SavedSceneSnapshot scene)
        {
            return JObject.FromObject(new { scenePath = scene.Path, sceneGuid = scene.Guid, sceneHandle = scene.Handle });
        }

        private static JObject RendererEvidence(RendererMaterialSlotTool.Target target)
        {
            return JObject.FromObject(new { rendererPath = target.Identity.rendererPath,
                rendererComponentId = target.Identity.componentId, rendererComponentType = target.Identity.componentType,
                rendererComponentIndex = target.Identity.componentIndex,
                slots = target.Renderer.sharedMaterials.Select(RendererMaterialSlotTool.MaterialIdentity).ToArray() });
        }

        private static Plan Build(JArray requests, JObject approvedScene)
        {
            var plan = new Plan();
            var before = new JArray();
            var rows = new JArray();
            foreach (JObject request in requests)
            {
                var rendererPath = Text(request, "rendererPath");
                var rendererId = Text(request, "rendererComponentId");
                var target = plan.Targets.FirstOrDefault(t => t.Identity.componentId == rendererId && t.Identity.rendererPath == rendererPath);
                if (target == null)
                {
                    var scenePath = RendererMaterialSlotTool.FindScenePath(rendererPath);
                    var scene = plan.Scene != null
                        && (plan.Scene.Path == scenePath
                            || (plan.Scene.IsUntitled && scenePath == "untitled:" + plan.Scene.Handle))
                        ? plan.Scene : SceneObjectCopyCore.ResolveSceneForWrite(scenePath, "renderer batch scene", approvedScene, "scene");
                    RendererMaterialSlotTool.ResolveTarget(rendererPath, rendererId, out target, scene);
                    if (plan.Scene == null) plan.Scene = scene;
                    else Verify(SceneEvidence(plan.Scene), SceneEvidence(scene));
                    if (!plan.Targets.Any(t => t.Identity.componentId == target.Identity.componentId)) { plan.Targets.Add(target); before.Add(RendererEvidence(target)); }
                }
                var path = RendererMaterialSlotTool.NormalizeMaterialPath(Text(request, "newMaterialAssetPath"));
                RendererMaterialSlotTool.MaterialEvidence next;
                if (!plan.Materials.TryGetValue(path, out next)) { next = RendererMaterialSlotTool.ReadMaterial(path, "new batch material"); plan.Materials.Add(path, next); }
                var slot = request["slotIndex"].Value<int>();
                var slots = target.Renderer.sharedMaterials;
                if (slot >= slots.Length) throw new InvalidOperationException("slotIndex is outside sharedMaterials.");
                var old = slots[slot] == null ? null : RendererMaterialSlotTool.ReadMaterialAsset(slots[slot], "before batch material");
                if (old != null) plan.BeforeMaterials.Add(old.Material);
                rows.Add(JObject.FromObject(new { rendererPath = target.Identity.rendererPath, rendererComponentId = target.Identity.componentId,
                    slotIndex = slot, newMaterialAssetPath = path, changed = old?.Identity != next.Identity,
                    beforeMaterial = RendererMaterialSlotTool.MaterialPayload(old), newMaterial = RendererMaterialSlotTool.MaterialPayload(next) }));
            }
            var sceneEvidence = SceneEvidence(plan.Scene);
            sceneEvidence["sceneFileVersion"] = approvedScene?["sceneFileVersion"]?.Value<string>() ?? plan.Scene.FileVersion;
            sceneEvidence["sceneFileDigest"] = plan.Scene.FileDigest;
            sceneEvidence["sceneMetaDigest"] = plan.Scene.MetaDigest;
            sceneEvidence["sceneMetaIdentity"] = plan.Scene.MetaIdentity;
            plan.Evidence = new JObject { ["scene"] = sceneEvidence, ["beforeRenderers"] = before, ["assignments"] = rows, ["afterRenderers"] = BuildExpected(before, rows) };
            return plan;
        }

        internal static object HandleCommand(JObject request)
        {
            Plan plan = null;
            var undoGroup = -1;
            var started = false;
            try
            {
                var rows = ValidateEnvelope(request);
                RendererMaterialSlotTool.RequireProject(request);
                var approvedScene = request["preview"]?.Value<bool>() == true ? null : request["previewScene"] as JObject;
                plan = Build(rows, approvedScene);
                var roots = plan.Targets.SelectMany(target => RendererMaterialSlotTool.RendererAssetRoots(target.Renderer))
                    .Concat(plan.BeforeMaterials)
                    .Concat(plan.Materials.Values.Select(material => material.Material))
                    .ToArray();
                var current = (JArray)plan.Evidence["assignments"];
                var changes = current.OfType<JObject>().Where(row => (bool)row["changed"])
                    .ToLookup(row => (string)row["rendererComponentId"], StringComparer.Ordinal);
                if (request["preview"]?.Value<bool>() == true)
                    return VRCForgeToolResult.Completed("Renderer assignments fully preflighted; no mutation.", new { schema = Schema, batch = true, preview = true, verified = true,
                        changed = changes.Count != 0,
                        mutationStarted = false, applied = false, committed = false, saved = false, sceneSaved = false, inMemoryReadback = false, readbackVerified = false, persistedReadback = false, persistenceState = "preview", plan = plan.Evidence,
                        assetDependencyHashes = AssetDependencyVersions.Capture(roots) });
                var bindings = request["previewAssignments"] as JArray;
                for (var i = 0; i < current.Count; i++)
                {
                    var bound = bindings?.ElementAtOrDefault(i);
                    var row = current[i];
                    if (bound == null || (string)bound["rendererComponentId"] != (string)row["rendererComponentId"]
                        || (int?)bound["slotIndex"] != (int?)row["slotIndex"]
                        || !SameMaterial(bound["beforeMaterial"], row["beforeMaterial"])
                        || !SameMaterial(bound["newMaterial"], row["newMaterial"]))
                        return VRCForgeToolResult.TargetChanged("The renderer slot or its material changed before execution.");
                }
                RendererMaterialSlotTool.VerifyDependencies(request["expectedAssetDependencyHashes"], roots);
                if (changes.Count == 0)
                    return VRCForgeToolResult.Completed("All renderer slots already use the requested materials.",
                        new { schema = Schema, batch = true, preview = false, verified = true, changed = false,
                            mutationStarted = false, applied = false, committed = false, commitState = "no_change", commitStateKnown = true,
                            saved = false, sceneSaved = false, inMemoryReadback = true, readbackVerified = true, persistedReadback = false,
                            persistenceState = "unchanged", assignmentCount = rows.Count, changedAssignmentCount = 0, rendererCount = plan.Targets.Count,
                            plan = plan.Evidence, readback = new { scene = SceneEvidence(plan.Scene), renderers = plan.Evidence["beforeRenderers"] } });
                Undo.IncrementCurrentGroup(); undoGroup = Undo.GetCurrentGroup(); Undo.SetCurrentGroupName("VRCForge: Set Renderer Material Slots");
                var journalChanges = new List<SceneMutationJournal.MaterialSlotChange>();
                foreach (var target in plan.Targets)
                {
                    var targetId = target.Identity.componentId;
                    if (!changes.Contains(targetId)) continue;
                    Undo.RegisterCompleteObjectUndo(target.Renderer, "VRCForge: Set Renderer Material Slots");
                    var slots = target.Renderer.sharedMaterials;
                    foreach (var row in changes[targetId])
                    {
                        var slotIndex = row["slotIndex"].Value<int>();
                        var nextMaterial = plan.Materials[row["newMaterialAssetPath"].Value<string>()].Material;
                        journalChanges.Add(new SceneMutationJournal.MaterialSlotChange
                        {
                            Renderer = target.Renderer,
                            SlotIndex = slotIndex,
                            BeforeMaterial = slots[slotIndex],
                            AgentWrittenMaterial = nextMaterial
                        });
                        slots[slotIndex] = nextMaterial;
                    }
                    started = true;
                    target.Renderer.sharedMaterials = slots;
                }
                Undo.FlushUndoRecordObjects();
                EditorSceneManager.MarkSceneDirty(plan.Scene.Scene);
                var sceneAfter = SceneEvidence(plan.Scene);
                var actual = new JArray(plan.Targets.Select(RendererEvidence));
                Verify(plan.Evidence["afterRenderers"], actual);
                Undo.CollapseUndoOperations(undoGroup);
                var journalEntryId = SceneMutationJournal.RecordMaterialSlots(
                    "vrc_set_renderer_material_slot",
                    "Set Renderer Material Slots",
                    plan.Scene.Scene,
                    journalChanges);
                return VRCForgeToolResult.Completed(
                    "Renderer assignments applied in memory and independently read back (" + SceneObjectCopyCore.SceneNotSavedNotice + ").",
                    new { schema = Schema, batch = true, preview = false, verified = true, changed = true,
                        mutationStarted = true, applied = true, committed = true, commitState = "committed", commitStateKnown = true,
                        saved = false, sceneSaved = false, inMemoryReadback = true, readbackVerified = true, persistedReadback = false,
                        persistenceState = "in_memory", sceneSaveNotice = SceneObjectCopyCore.SceneNotSavedNotice,
                        sceneMutationJournalId = journalEntryId,
                        coreInstanceId = SceneMutationJournal.EffectiveInstanceId,
                        assignmentCount = rows.Count, changedAssignmentCount = journalChanges.Count, rendererCount = plan.Targets.Count, plan = plan.Evidence,
                        readback = new { scene = sceneAfter, renderers = actual } });
            }
            catch (Exception exception)
            {
                if (!started && exception is VRCForgeTargetChangedException)
                    return VRCForgeToolResult.TargetChanged(exception.Message);
                if (!started)
                    return VRCForgeToolResult.RejectedBeforeMutation("renderer_material_slots_batch_rejected", exception.Message,
                        "unity_core_tool", "pre_mutation_validation", exception: exception);
                var restored = false;
                if (started && plan != null)
                {
                    try
                    {
                        Undo.RevertAllDownToGroup(undoGroup);
                        var restoredScene = SceneObjectCopyCore.ResolveLoadedSceneSnapshot(plan.Scene.Scene, "restored renderer batch scene");
                        Verify(SceneEvidence(plan.Scene), SceneEvidence(restoredScene));
                        Verify(plan.Evidence["beforeRenderers"], ReadRenderers(plan, restoredScene));
                        restored = true;
                    }
                    catch { }
                }
                return VRCForgeToolResult.FailedWithException("renderer_material_slots_batch_failed",
                    exception.Message,
                    exception,
                    new { schema = Schema, batch = true, verified = false, mutationStarted = started, applied = false, committed = false,
                        sceneSaved = false, inMemoryReadback = false, readbackVerified = false, persistedReadback = false, restored, commitState = started ? (restored ? "rolled_back" : "unknown") : "not_started",
                        commitStateKnown = !started || restored, checkpointRecoveryRequired = started && !restored });
            }
        }

        private static JArray ReadRenderers(Plan plan, SavedSceneSnapshot observedScene)
        {
            var actual = new JArray();
            foreach (var before in plan.Targets)
            {
                RendererMaterialSlotTool.Target target;
                RendererMaterialSlotTool.ResolveTarget(before.Identity.rendererPath, before.Identity.componentId, out target, observedScene);
                actual.Add(RendererEvidence(target));
            }
            return actual;
        }
    }
}
