using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.SceneManagement;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    [VRCForgeCommand(
        toolId: "vrc_set_renderer_material_slot",
        PreviewMode = VRCForgePreviewMode.Explicit,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "when-to-use: preview or set exact Renderer.sharedMaterials slots to persistent Assets/*.mat assets. A slot already using the requested material succeeds unchanged. when-NOT-to-use: do not mix scenes or single and batch inputs, edit shader properties, or submit a batch without component identities. Negative example: do not replace all face materials to change one expression slot.")]
    public static class RendererMaterialSlotTool
    {
        private const string ResultSchema = "vrcforge.renderer_material_slot.v1";

        public class Parameters
        {
            [VRCForgeInput("Optional 1..256 exact slot assignments in one saved scene; mutually exclusive with single-slot fields.", IsRequired = false)] public object[] assignments { get; set; }
            [VRCForgeInput("Renderer and material identities of the selected slots.", IsRequired = false)] public object previewAssignments { get; set; }
            [VRCForgeInput("Scene identity from preview.", IsRequired = false)] public object previewScene { get; set; }
            [VRCForgeInput("Imported asset dependency versions from preview, required for apply.", IsRequired = false)] public object expectedAssetDependencyHashes { get; set; }

            [VRCForgeInput("Exact loaded-scene renderer hierarchy path; required when assignments is absent.", IsRequired = false)] public string rendererPath { get; set; } = "";
            [VRCForgeInput("Required stable RendererComponentIdentity id.", IsRequired = false)] public string rendererComponentId { get; set; } = "";
            [VRCForgeInput("One zero-based sharedMaterials slot; required when assignments is absent.", IsRequired = false)] public int? slotIndex { get; set; }
            [VRCForgeInput("One persistent Assets/*.mat main asset; required when assignments is absent.", IsRequired = false)] public string newMaterialAssetPath { get; set; } = "";
            [VRCForgeInput("Optional project root.", IsRequired = false)] public string expectedProjectPath { get; set; } = "";
            [VRCForgeInput("Return all validated preconditions without mutation.", IsRequired = false)] public bool? preview { get; set; } = false;
            [VRCForgeInput("Preview scene path.", IsRequired = false)] public string expectedScenePath { get; set; } = "";
            [VRCForgeInput("Preview scene GUID.", IsRequired = false)] public string expectedSceneGuid { get; set; } = "";
            [VRCForgeInput("Preview scene handle.", IsRequired = false)] public int? expectedSceneHandle { get; set; }
            [VRCForgeInput("Preview renderer component type.", IsRequired = false)] public string expectedRendererComponentType { get; set; } = "";
            [VRCForgeInput("Preview renderer component index.", IsRequired = false)] public int? expectedRendererComponentIndex { get; set; }
            [VRCForgeInput("Preview before material asset path.", IsRequired = false)] public string expectedBeforeMaterialAssetPath { get; set; } = "";
            [VRCForgeInput("Explicit preview evidence that the original slot is empty; omit for a nonempty slot.", IsRequired = false)] public bool? expectedBeforeMaterialIsNull { get; set; }
            [VRCForgeInput("Preview before material GUID.", IsRequired = false)] public string expectedBeforeMaterialGuid { get; set; } = "";
            [VRCForgeInput("Preview before material local file ID.", IsRequired = false)] public long? expectedBeforeMaterialLocalId { get; set; }
            [VRCForgeInput("Preview new material GUID.", IsRequired = false)] public string expectedNewMaterialGuid { get; set; } = "";
            [VRCForgeInput("Preview new material local file ID.", IsRequired = false)] public long? expectedNewMaterialLocalId { get; set; }
        }

        internal sealed class Target
        {
            internal SavedSceneSnapshot Scene;
            internal Renderer Renderer;
            internal RendererComponentIdentityEvidence Identity;
        }

        public static object HandleCommand(JObject parameters)
        {
            if (parameters?["assignments"] != null) return UnityRendererMaterialSlotsBatch.HandleCommand(parameters);
            var mutationStarted = false;
            var undoGroup = -1;
            var beforeSlots = new string[0];
            Target target = null;
            try
            {
                var path = Required(parameters, "rendererPath");
                var componentId = LowerHex(parameters, "rendererComponentId", 64, !IsPreview(parameters));
                var slot = RequiredInt(parameters, "slotIndex");
                var newPath = NormalizeMaterialPath(Required(parameters, "newMaterialAssetPath"));
                RequireProject(parameters);
                var scene = SceneObjectCopyCore.ResolveSceneForWrite(FindScenePath(path), "renderer scene", IsPreview(parameters) ? null : parameters);
                ResolveTarget(path, componentId, out target, scene);
                var materialEvidence = ReadMaterial(newPath, "new material");
                var slots = target.Renderer.sharedMaterials;
                if (slot < 0 || slot >= slots.Length)
                    throw new InvalidOperationException("slotIndex is outside sharedMaterials.");
                var before = slots[slot];
                var beforeEvidence = before == null ? null : ReadMaterialAsset(before, "before material");
                var newMaterial = materialEvidence.Material;
                var changed = beforeEvidence?.Identity != materialEvidence.Identity;
                var preview = IsPreview(parameters);
                var roots = RendererAssetRoots(target.Renderer)
                    .Concat(new UnityEngine.Object[] { before, newMaterial }).ToArray();
                if (preview)
                    return VRCForgeToolResult.Completed("Renderer material slot preconditions verified; no mutation performed.",
                        Payload(target, slot, beforeEvidence, materialEvidence, true, changed,
                            dependencyHashes: AssetDependencyVersions.Capture(roots)));
                RequireApplyFields(parameters, target, scene, componentId, slot, beforeEvidence, materialEvidence);
                VerifyDependencies(parameters["expectedAssetDependencyHashes"], roots);
                if (!changed)
                    return VRCForgeToolResult.Completed("The renderer slot already uses the requested material.",
                        Payload(target, slot, beforeEvidence, materialEvidence, false, false));
                beforeSlots = slots.Select(MaterialIdentity).ToArray();
                {
                    Undo.IncrementCurrentGroup();
                    undoGroup = Undo.GetCurrentGroup();
                    Undo.SetCurrentGroupName("VRCForge: Set Renderer Material Slot");
                    Undo.RegisterCompleteObjectUndo(target.Renderer, "VRCForge: Set Renderer Material Slot");
                    mutationStarted = true;
                    slots[slot] = newMaterial;
                    target.Renderer.sharedMaterials = slots;
                    EditorSceneManager.MarkSceneDirty(scene.Scene);
                    VerifySlots(target.Renderer, beforeSlots, slot, materialEvidence);
                    Undo.CollapseUndoOperations(undoGroup);
                    var journalEntryId = SceneMutationJournal.RecordMaterialSlots(
                        "vrc_set_renderer_material_slot",
                        "Set Renderer Material Slot",
                        scene.Scene,
                        new[]
                        {
                            new SceneMutationJournal.MaterialSlotChange
                            {
                                Renderer = target.Renderer,
                                SlotIndex = slot,
                                BeforeMaterial = before,
                                AgentWrittenMaterial = newMaterial
                            }
                        });
                    var receipt = Payload(target, slot, beforeEvidence, materialEvidence, false, true, journalEntryId);
                    return VRCForgeToolResult.Completed(
                        "Renderer material slot updated in memory (" + SceneObjectCopyCore.SceneNotSavedNotice + ").",
                        receipt);
                }
            }
            catch (Exception exception)
            {
                if (!mutationStarted && exception is VRCForgeTargetChangedException)
                    return VRCForgeToolResult.TargetChanged(exception.Message, "write_preflight");
                if (!mutationStarted)
                    return VRCForgeToolResult.RejectedBeforeMutation("renderer_material_slot_rejected", exception.Message,
                        "unity_core_tool", "pre_mutation_validation", exception: exception);
                if (mutationStarted)
                {
                    try
                    {
                        if (undoGroup >= 0) Undo.RevertAllDownToGroup(undoGroup);
                        Target restoredTarget;
                        ResolveTarget(parameters?["rendererPath"]?.ToString() ?? "", parameters?["rendererComponentId"]?.ToString() ?? "", out restoredTarget, target?.Scene);
                        if (restoredTarget.Renderer.sharedMaterials.Select(MaterialIdentity).SequenceEqual(beforeSlots))
                            return VRCForgeToolResult.Failed("Renderer material slot apply failed; Undo restored the in-memory renderer slots.",
                                new { schema = ResultSchema, mutationStarted = true, applied = false, committed = false, sceneSaved = false, inMemoryReadback = false, readbackVerified = false, persistedReadback = false, restored = true });
                    }
                    catch { }
                }
                return VRCForgeToolResult.FailedWithException(exception.Message,
                    exception,
                    new { schema = ResultSchema, mutationStarted, applied = false, committed = false, sceneSaved = false, inMemoryReadback = false, readbackVerified = false, persistedReadback = false, restored = mutationStarted ? (bool?)false : null });
            }
        }

        private static object Payload(Target target, int slot, MaterialEvidence before, MaterialEvidence next,
            bool preview, bool changed, string journalEntryId = "", JObject dependencyHashes = null)
        {
            var scene = target.Scene;
            var identity = target.Identity;
            var applied = !preview && changed;
            return new
            {
                schema = ResultSchema, operation = "set_renderer_material_slot", preview, changed, verified = !preview,
                mutationStarted = applied, applied, committed = applied, saved = false, sceneSaved = false,
                commitState = preview ? "not_started" : applied ? "committed" : "no_change", commitStateKnown = true,
                inMemoryReadback = !preview, readbackVerified = !preview,
                persistedReadback = false,
                persistenceState = preview ? "preview" : applied ? "in_memory" : "unchanged",
                sceneSaveNotice = applied ? SceneObjectCopyCore.SceneNotSavedNotice : "",
                sceneMutationJournalId = journalEntryId ?? string.Empty,
                coreInstanceId = applied ? SceneMutationJournal.EffectiveInstanceId : string.Empty,
                projectPath = Directory.GetParent(Application.dataPath).FullName,
                rendererPath = identity.rendererPath, rendererComponentId = identity.componentId,
                rendererComponentType = identity.componentType, rendererComponentIndex = identity.componentIndex,
                assetDependencyHashes = dependencyHashes,
                scenePath = scene.Path, sceneGuid = scene.Guid, sceneHandle = scene.Handle,
                sceneFileVersion = scene.FileVersion, sceneFileDigest = scene.FileDigest,
                sceneMetaDigest = scene.MetaDigest, sceneMetaIdentity = scene.MetaIdentity,
                slotIndex = slot,
                beforeMaterial = MaterialPayload(before), newMaterial = MaterialPayload(next),
                newMaterialAssetPath = next.Path, newMaterialAssetGuid = next.Guid, newMaterialAssetLocalId = next.LocalId,
                preconditions = new { exactScene = true, exactRendererIdentity = true, exactSlot = true,
                    expectedBeforeMaterial = before == null ? "null" : before.Identity, exactNewPersistentMaterial = true,
                    hierarchyPathIsDisplayOnly = true }
            };
        }

        internal static object MaterialPayload(MaterialEvidence evidence)
        {
            if (evidence == null) return null;
            return new { assetPath = evidence.Path, assetGuid = evidence.Guid, assetLocalId = evidence.LocalId };
        }

        internal static IEnumerable<UnityEngine.Object> RendererAssetRoots(Renderer renderer)
        {
            var source = PrefabUtility.GetCorrespondingObjectFromSource(renderer);
            if (source != null) yield return source;
            var meshFilter = renderer.GetComponent<MeshFilter>();
            var mesh = renderer is SkinnedMeshRenderer skinned ? skinned.sharedMesh
                : meshFilter != null ? meshFilter.sharedMesh : null;
            if (mesh != null && EditorUtility.IsPersistent(mesh)) yield return mesh;
        }

        internal static void VerifyDependencies(JToken expected, UnityEngine.Object[] roots)
        {
            try { AssetDependencyVersions.Verify(expected, roots); }
            catch (InvalidOperationException exception) { throw new VRCForgeTargetChangedException(exception.Message); }
        }

        private static bool IsPreview(JObject p) { return p?["preview"]?.Value<bool?>() ?? false; }
        private static string Required(JObject p, string key) { var v = p?[key]?.ToString()?.Trim(); if (string.IsNullOrEmpty(v)) throw new InvalidOperationException(key + " is required."); return v; }
        private static int RequiredInt(JObject p, string key) { if (p?[key]?.Type != JTokenType.Integer) throw new InvalidOperationException(key + " is required."); return p[key].Value<int>(); }
        private static string LowerHex(JObject p, string key, int length, bool required) { var v = p?[key]?.ToString()?.Trim() ?? ""; if (required && (v.Length != length || v.Any(c => !Uri.IsHexDigit(c)))) throw new InvalidOperationException(key + " must be a lowercase hexadecimal identity."); return v.ToLowerInvariant(); }
        internal static void RequireProject(JObject p) { var expected = p?["expectedProjectPath"]?.ToString()?.Trim(); if (string.IsNullOrWhiteSpace(expected)) return; var actual = Path.GetFullPath(Directory.GetParent(Application.dataPath).FullName).TrimEnd('\\', '/'); if (!string.Equals(actual, Path.GetFullPath(expected).TrimEnd('\\', '/'), StringComparison.OrdinalIgnoreCase)) throw new VRCForgeTargetChangedException("The Unity project no longer matches the selected project."); }
        internal static string NormalizeMaterialPath(string raw) { var p = raw.Replace('\\', '/'); if (!p.StartsWith("Assets/", StringComparison.Ordinal) || !p.EndsWith(".mat", StringComparison.Ordinal) || p.Contains("..") || p.StartsWith("Packages/", StringComparison.Ordinal)) throw new InvalidOperationException("newMaterialAssetPath must be one main persistent Assets/*.mat asset."); return p; }
        internal static SavedSceneSnapshot ResolveTarget(string rendererPath, string componentId, out Target output, SavedSceneSnapshot observedScene = null)
        {
            var scenePath = FindScenePath(rendererPath);
            var scene = observedScene != null
                && (observedScene.Path == scenePath
                    || (observedScene.IsUntitled && scenePath == "untitled:" + observedScene.Handle))
                ? observedScene
                : SceneObjectCopyCore.ResolveSavedSceneOwner(scenePath, "renderer scene");
            var gameObject = SceneObjectCopyCore.ResolveUniqueGameObject(scene.Scene, rendererPath, "renderer path");
            var renderers = gameObject.GetComponents<Renderer>().Where(r => r != null).ToList();
            if (string.IsNullOrEmpty(componentId) && renderers.Count != 1)
                throw new InvalidOperationException("The renderer path or stable component identity is missing, ambiguous, or drifted.");
            var matches = renderers.Select(r =>
            {
                try { return RendererComponentIdentity.Create(r); }
                catch { if (string.IsNullOrEmpty(componentId)) throw; return null; }
            }).Where(identity => identity != null && (string.IsNullOrEmpty(componentId) || identity.componentId == componentId)).ToList();
            if (matches.Count != 1) throw new InvalidOperationException("The renderer path or stable component identity is missing, ambiguous, or drifted.");
            var identity = matches[0];
            output = new Target { Scene = scene, Renderer = identity.renderer, Identity = identity };
            return scene;
        }
        internal static string FindScenePath(string rendererPath)
        {
            var loaded = Enumerable.Range(0, SceneManager.sceneCount)
                .Select(SceneManager.GetSceneAt)
                .Where(s => s.IsValid() && s.isLoaded)
                .ToList();
            var path = rendererPath ?? "";
            var root = path.Split('/')[0];
            var withRoot = loaded.Where(s => s.GetRootGameObjects().Any(g => g.name == root)).ToList();
            if (withRoot.Count != 1 || withRoot[0].GetRootGameObjects().Count(g => g.name == root) != 1)
                throw new InvalidOperationException("rendererPath does not select exactly one loaded scene hierarchy.");
            var candidate = withRoot[0];
            return string.IsNullOrEmpty(candidate.path) ? "untitled:" + candidate.handle : candidate.path;
        }
        internal static MaterialEvidence ReadMaterial(string path, string label)
        {
            var root = Path.GetFullPath(Directory.GetParent(Application.dataPath).FullName)
                .TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar)
                + Path.DirectorySeparatorChar;
            var full = Path.GetFullPath(Path.Combine(root, path));
            if (!full.StartsWith(root, StringComparison.OrdinalIgnoreCase))
                throw new InvalidOperationException(label + " escaped the project root.");
            var material = AssetDatabase.LoadAssetAtPath<Material>(path);
            if (material == null || !AssetDatabase.IsMainAsset(material))
                throw new InvalidOperationException(label + " is not a persistent main material asset.");
            return ReadMaterialAsset(material, label);
        }

        internal static MaterialEvidence ReadMaterialAsset(Material material, string label)
        {
            if (!EditorUtility.IsPersistent(material)
                || !AssetDatabase.TryGetGUIDAndLocalFileIdentifier(material, out string guid, out long localId)
                || string.IsNullOrEmpty(guid) || localId == 0)
                throw new InvalidOperationException(label + " has no persistent material identity.");
            return new MaterialEvidence { Material = material, Path = AssetDatabase.GetAssetPath(material), Guid = guid, LocalId = localId };
        }

        internal static string MaterialIdentity(Material material)
        {
            return material == null ? "null" : ReadMaterialAsset(material, "renderer slot material").Identity;
        }
        private static void RequireApplyFields(JObject p, Target t, SavedSceneSnapshot s, string id, int slot, MaterialEvidence before, MaterialEvidence next)
        {
            var nullEvidence = p["expectedBeforeMaterialIsNull"];
            var expectsNull = nullEvidence?.Type == JTokenType.Boolean && nullEvidence.Value<bool>();
            var beforeSpecified = nullEvidence != null || new[] { "expectedBeforeMaterialAssetPath", "expectedBeforeMaterialGuid", "expectedBeforeMaterialLocalId" }.Any(key => p.Property(key) != null);
            var beforeMatches = !beforeSpecified || (before == null
                ? expectsNull && !new[] { "expectedBeforeMaterialAssetPath", "expectedBeforeMaterialGuid", "expectedBeforeMaterialLocalId" }.Any(key => p.Property(key) != null)
                : nullEvidence == null
                    && (p.Property("expectedBeforeMaterialAssetPath") == null || Required(p, "expectedBeforeMaterialAssetPath") == before.Path)
                    && (p.Property("expectedBeforeMaterialGuid") == null || Required(p, "expectedBeforeMaterialGuid") == before.Guid)
                    && (p["expectedBeforeMaterialLocalId"] == null || p["expectedBeforeMaterialLocalId"].Value<long>() == before.LocalId));
            var expectedScenePath = (p?["expectedScenePath"]?.ToString()?.Trim() ?? "").Replace('\\', '/');
            var expectedSceneGuid = p?["expectedSceneGuid"]?.ToString()?.Trim() ?? "";
            var expectedCompType = p?["expectedRendererComponentType"]?.ToString()?.Trim() ?? "";
            var expectedNewMatGuid = p?["expectedNewMaterialGuid"]?.ToString()?.Trim() ?? "";
            if ((!string.IsNullOrEmpty(expectedScenePath) && expectedScenePath != s.Path)
                || (!string.IsNullOrEmpty(expectedSceneGuid) && !string.Equals(expectedSceneGuid, s.Guid, StringComparison.OrdinalIgnoreCase))
                || (!string.IsNullOrEmpty(expectedCompType) && expectedCompType != t.Identity.componentType)
                || (p["expectedRendererComponentIndex"] != null && p["expectedRendererComponentIndex"].Value<int>() != t.Identity.componentIndex)
                || (!string.IsNullOrEmpty(expectedNewMatGuid) && !string.Equals(expectedNewMatGuid, next.Guid, StringComparison.OrdinalIgnoreCase))
                || (p["expectedNewMaterialLocalId"] != null && p["expectedNewMaterialLocalId"].Value<long>() != next.LocalId)
                || !beforeMatches)
                throw new VRCForgeTargetChangedException("The renderer material slot target changed before execution.");
        }
        private static void VerifySlots(Renderer r, string[] before, int slot, MaterialEvidence next)
        {
            var after = r.sharedMaterials; if (after.Length != before.Length || MaterialIdentity(after[slot]) != next.Identity || Enumerable.Range(0, before.Length).Any(i => i != slot && MaterialIdentity(after[i]) != before[i])) throw new InvalidOperationException("Renderer material slots did not persist exactly.");
        }
        internal sealed class MaterialEvidence
        {
            internal Material Material;
            internal string Path;
            internal string Guid;
            internal long LocalId;
            internal string Identity => Path + "|" + Guid + "|" + LocalId.ToString(System.Globalization.CultureInfo.InvariantCulture);
        }
    }
}
