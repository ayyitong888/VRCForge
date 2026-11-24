using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using VRCForge.Core.MCP;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;

namespace VRCForge.Editor
{
    [VRCForgeCommand(
        toolId: "vrc_set_constraint_sources",
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Preview or replace the ordered sources of one exact saved-scene constraint through a fixed compatibility schema."
    )]
    public static class ConstraintSourceTool
    {
        public const string ToolName = "vrc_set_constraint_sources";

        private const string ResultSchema = "vrcforge.constraint_source_write.v1";
        private const string SourcesDigestSchema = "vrcforge.constraint_sources_digest.v1";
        private const string ComponentDigestSchema = "vrcforge.constraint_component.v1";
        private const string StructuredSchemaId = "vrcforge.constraint_sources.fixed.v1";
        private const int MaximumSources = 64;

        public class Parameters
        {
            [VRCForgeInput("Saved scene asset path.", IsRequired = true)] public string scenePath { get; set; } = "";
            [VRCForgeInput("Exact hierarchy path of the constraint host.", IsRequired = true)] public string gameObjectPath { get; set; } = "";
            [VRCForgeInput("Constraint kind from the fixed compatibility schema.", IsRequired = true)] public string constraintKind { get; set; } = "";
            [VRCForgeInput("Zero-based matching constraint component index.", IsRequired = false)] public int? componentIndex { get; set; } = 0;
            [VRCForgeInput("Ordered typed constraint-source entries.", IsRequired = true)] public object[] sources { get; set; } = new object[0];
            [VRCForgeInput("Loaded scene and object instances from preview.", IsRequired = false)] public object previewInstances { get; set; }
            [VRCForgeInput("Ordered source identities and weights observed in the preview.", IsRequired = false)] public object[] previewSources { get; set; }
            [VRCForgeInput("Requested source identities resolved during preview.", IsRequired = false)] public string[] targetSourceObjectIds { get; set; }
            [VRCForgeInput("Return a verified non-mutating preview.", IsRequired = false)] public bool? preview { get; set; } = false;
            [VRCForgeInput("Save the scene during apply; required for apply.", IsRequired = false)] public bool? saveScene { get; set; } = false;
            [VRCForgeInput("Expected active Unity project root.", IsRequired = false)] public string expectedProjectPath { get; set; } = "";
            [VRCForgeInput("Expected saved scene path.", IsRequired = false)] public string expectedScenePath { get; set; } = "";
            [VRCForgeInput("Expected scene GUID.", IsRequired = false)] public string expectedSceneGuid { get; set; } = "";
            [VRCForgeInput("Expected scene handle.", IsRequired = false)] public int? expectedSceneHandle { get; set; }
            [VRCForgeInput("Scene disk version captured by preview.", IsRequired = false)] public string expectedSceneFileVersion { get; set; }
            [VRCForgeInput("Expected constraint host hierarchy path.", IsRequired = false)] public string expectedGameObjectPath { get; set; } = "";
            [VRCForgeInput("Expected constraint kind.", IsRequired = false)] public string expectedConstraintKind { get; set; } = "";
            [VRCForgeInput("Expected concrete constraint component type.", IsRequired = false)] public string expectedComponentType { get; set; } = "";
            [VRCForgeInput("Expected constraint component index.", IsRequired = false)] public int? expectedComponentIndex { get; set; }
            [VRCForgeInput("Expected constraint component identity.", IsRequired = false)] public string expectedComponentId { get; set; } = "";
            [VRCForgeInput("Expected constraint component GlobalObjectId.", IsRequired = false)] public string expectedComponentGlobalId { get; set; } = "";
        }

        private static readonly Dictionary<string, string> ComponentTypes =
            new Dictionary<string, string>(StringComparer.Ordinal)
            {
                { "position", "VRC.SDK3.Dynamics.Constraint.Components.VRCPositionConstraint" },
                { "rotation", "VRC.SDK3.Dynamics.Constraint.Components.VRCRotationConstraint" },
                { "scale", "VRC.SDK3.Dynamics.Constraint.Components.VRCScaleConstraint" },
                { "parent", "VRC.SDK3.Dynamics.Constraint.Components.VRCParentConstraint" },
                { "aim", "VRC.SDK3.Dynamics.Constraint.Components.VRCAimConstraint" },
                { "look_at", "VRC.SDK3.Dynamics.Constraint.Components.VRCLookAtConstraint" }
            };

        private static readonly HashSet<string> AllowedRequestKeys = new HashSet<string>(
            new[]
            {
                "scenePath",
                "gameObjectPath",
                "constraintKind",
                "componentIndex",
                "sources",
                "previewSources",
                "previewInstances",
                "targetSourceObjectIds",
                "preview",
                "saveScene",
                "expectedProjectPath",
                "expectedScenePath",
                "expectedSceneGuid",
                "expectedSceneHandle",
                "expectedSceneFileVersion",
                "expectedGameObjectPath",
                "expectedConstraintKind",
                "expectedComponentType",
                "expectedComponentIndex",
                "expectedComponentId",
                "expectedComponentGlobalId"
            },
            StringComparer.Ordinal
        );

        static ConstraintSourceTool()
        {
            TypedStructuredListCore.Register(BuildCompatibilitySchema());
        }

        public static object HandleCommand(JObject @params)
        {
            try
            {
                var parameters = @params ?? new JObject();
                RejectUnknownRequestKeys(parameters);
                var scenePath = (parameters["scenePath"]?.ToString() ?? string.Empty).Trim();
                var gameObjectPath = ReadRequiredString(parameters, "gameObjectPath");
                var constraintKind = ReadConstraintKind(parameters);
                var componentIndex = ReadBoundedInt(parameters, "componentIndex", 0, 31);
                var sources = ReadRequiredArray(parameters, "sources");
                var preview = ReadOptionalBool(parameters, "preview", false);
                var saveScene = ReadOptionalBool(parameters, "saveScene", false);
                if (preview && saveScene)
                {
                    throw new ConstraintSourceToolException("Preview cannot save a scene.");
                }

                var snapshot = CaptureSnapshot(
                    scenePath,
                    gameObjectPath,
                    constraintKind,
                    componentIndex,
                    sources,
                    approval: !preview || parameters["previewSources"] != null ? parameters : null
                );
                if (preview)
                {
                    return Success(snapshot, snapshot, true, false, false);
                }

                ValidateExpected(parameters, snapshot);
                if (!snapshot.WouldChange)
                {
                    return Success(snapshot, snapshot, false, false, false);
                }
                return Apply(snapshot);
            }
            catch (VRCForgeTargetChangedException exception)
            {
                return VRCForgeToolResult.TargetChanged(exception.Message, "write_preflight");
            }
            catch (Exception exception) when (exception is ConstraintSourceToolException || exception is SceneObjectCopyException)
            {
                return VRCForgeToolResult.RejectedBeforeMutation(
                    "constraint_source_rejected", exception.Message, "unity_core", "write_preflight");
            }
            catch (Exception exception)
            {
                return VRCForgeToolResult.RejectedBeforeMutation("constraint_source_failed",
                    "Constraint source operation failed: " + exception.Message,
                    "unity_core", "write_preflight", exception: exception);
            }
        }

        private static object Apply(ConstraintSourceSnapshot snapshot)
        {
            var mutationStarted = false;
            var undoGroup = -1;
            SceneMutationJournal.SerializedStateSnapshot beforeSerializedState = null;
            try
            {
                beforeSerializedState = SceneMutationJournal.CaptureSerializedComponent(snapshot.Component);
                Undo.IncrementCurrentGroup();
                undoGroup = Undo.GetCurrentGroup();
                Undo.SetCurrentGroupName("VRCForge: Set Constraint Sources");
                Undo.RecordObject(snapshot.Component, "VRCForge: Set Constraint Sources");
                mutationStarted = true;
                TypedStructuredListCore.Apply(snapshot.Component, snapshot.Plan);
                EditorUtility.SetDirty(snapshot.Component);
                Undo.FlushUndoRecordObjects();
                EditorSceneManager.MarkSceneDirty(snapshot.Scene.Scene);

                var readback = CaptureSnapshot(
                    snapshot.Scene.IsUntitled ? "untitled:" + snapshot.Scene.Handle : snapshot.Scene.Path,
                    snapshot.GameObjectPath,
                    snapshot.ConstraintKind,
                    snapshot.ComponentIndex,
                    ToRequestArray(snapshot.TargetSources),
                    priorScene: snapshot.Scene
                );
                if (readback.Scene.Guid != snapshot.Scene.Guid
                    || readback.Scene.Handle != snapshot.Scene.Handle
                    || readback.ComponentId != snapshot.ComponentId
                    || readback.ComponentGlobalId != snapshot.ComponentGlobalId
                    || readback.BeforeSourcesDigest != snapshot.TargetSourcesDigest
                    || readback.TargetSourcesDigest != snapshot.TargetSourcesDigest
                    || readback.WouldChange)
                {
                    throw new ConstraintSourceToolException("Constraint source in-memory readback did not match the approved order.");
                }
                Undo.CollapseUndoOperations(undoGroup);
                var journalEntryId = SceneMutationJournal.RecordComponentSerializedDiff(
                    ToolName,
                    "Set Constraint Sources",
                    snapshot.Scene.Scene,
                    snapshot.Component,
                    beforeSerializedState);
                return Success(snapshot, readback, false, true, false, journalEntryId);
            }
            catch (Exception exception) when (mutationStarted)
            {
                var restored = TryRestoreBeforeSources(snapshot, undoGroup);
                return BuildMutationFailure(restored, exception);
            }
        }

        private static object BuildMutationFailure(bool restored, Exception exception = null)
        {
            var message = restored
                ? "Constraint source operation failed after restoring the verified pre-state."
                : "Constraint source operation failed; checkpoint restore is required.";
            var payload = new
                {
                    schema = ResultSchema,
                    mutationStarted = true,
                    restored,
                    cleanupVerified = restored,
                    cleanupRequired = !restored,
                    checkpointRestoreRequired = !restored,
                    operationState = restored ? "restored" : "checkpoint_restore_required",
                    nextAction = restored
                        ? "Read back the restored target and correct the reported cause before requesting another write."
                        : "Use the checkpoint recovery flow with user approval before retrying this write."
                };
            return exception == null ? VRCForgeToolResult.Failed(message, payload)
                : VRCForgeToolResult.FailedWithException(message, message + " " + exception.Message, exception, payload);
        }

        private static bool TryRestoreBeforeSources(ConstraintSourceSnapshot snapshot, int undoGroup)
        {
            try
            {
                if (snapshot == null
                    || snapshot.Component == null
                    || snapshot.Scene == null
                    || !snapshot.Scene.Scene.IsValid()
                    || !snapshot.Scene.Scene.isLoaded)
                {
                    return false;
                }
                Undo.FlushUndoRecordObjects();
                if (undoGroup >= 0)
                {
                    Undo.RevertAllDownToGroup(undoGroup);
                }
                else
                {
                    TypedStructuredListCore.RestoreOriginal(snapshot.Component, snapshot.Plan);
                    EditorUtility.SetDirty(snapshot.Component);
                    Undo.FlushUndoRecordObjects();
                }
                var restored = CaptureSnapshot(
                    snapshot.Scene.IsUntitled ? "untitled:" + snapshot.Scene.Handle : snapshot.Scene.Path,
                    snapshot.GameObjectPath,
                    snapshot.ConstraintKind,
                    snapshot.ComponentIndex,
                    ToRequestArray(snapshot.BeforeSources),
                    priorScene: snapshot.Scene
                );
                return restored.Scene.Guid == snapshot.Scene.Guid
                    && restored.Scene.Handle == snapshot.Scene.Handle
                    && restored.Scene.MetaDigest == snapshot.Scene.MetaDigest
                    && restored.Scene.MetaIdentity == snapshot.Scene.MetaIdentity
                    && restored.ComponentId == snapshot.ComponentId
                    && restored.ComponentGlobalId == snapshot.ComponentGlobalId
                    && restored.BeforeSourcesDigest == snapshot.BeforeSourcesDigest
                    && !restored.WouldChange;
            }
            catch (Exception)
            {
                return false;
            }
        }

        private static VRCForgeTargetChangedException DeletedPreviewObject(
            SavedSceneSnapshot scene, string path, Type type, int index, bool resolved)
        {
            // A path lookup only explains the refusal. Its result is never used for a write.
            if (!resolved && !string.IsNullOrEmpty(path))
            {
                var parts = path.Split(new[] { '/' }, 2);
                resolved = scene.Scene.GetRootGameObjects().Where(root => root.name == parts[0])
                    .Select(root => parts.Length == 1 ? root.transform : root.transform.Find(parts[1]))
                    .Any(item => item != null && item.GetComponents(type).Length > index);
            }
            return new VRCForgeTargetChangedException(resolved
                ? "预览时的物体已删除，现在这个是新建的" : "预览时的物体已删除");
        }

        private static ConstraintSourceSnapshot CaptureSnapshot(
            string scenePath,
            string gameObjectPath,
            string constraintKind,
            int componentIndex,
            JArray requestedSources,
            JObject approval = null,
            SavedSceneSnapshot priorScene = null)
        {
            var scene = priorScene == null
                ? SceneObjectCopyCore.ResolveLoadedSceneSnapshot(
                    SceneObjectCopyCore.ResolveLoadedScene(scenePath, "constraint scene", true), "constraint scene")
                : SceneObjectCopyCore.ReadSavedScene(priorScene, "constraint scene");
            var normalizedHostPath = NormalizeHierarchyPath(gameObjectPath, "gameObjectPath");
            string componentTypeName;
            if (!ComponentTypes.TryGetValue(constraintKind, out componentTypeName))
            {
                throw new ConstraintSourceToolException("constraintKind is unsupported.");
            }
            var componentType = ResolveExactType(componentTypeName);
            var instances = approval?["previewInstances"] as JObject;
            var sameLoad = (int?)instances?["previewSceneHandle"] == scene.Handle
                && (string)instances["previewEditorSession"] == EditorAnalyticsSessionInfo.id.ToString();
            Component component;
            var componentBinding = (string)approval?["expectedComponentGlobalId"];
            if (!string.IsNullOrEmpty(componentBinding))
            {
                component = GlobalObjectId.TryParse(componentBinding, out var id)
                    ? GlobalObjectId.GlobalObjectIdentifierToObjectSlow(id) as Component : null;
                if (sameLoad && component?.GetInstanceID() != (int?)instances["previewComponentId"])
                    throw DeletedPreviewObject(scene, normalizedHostPath, componentType, componentIndex, component != null);
                if (component == null || component.GetType() != componentType || component.gameObject.scene != scene.Scene)
                    throw new VRCForgeTargetChangedException("The previewed constraint component was replaced or removed.");
            }
            else
            {
                var host = SceneObjectCopyCore.ResolveUniqueGameObject(scene.Scene, normalizedHostPath, "constraint host");
                var components = host.GetComponents(componentType);
                if (componentIndex < 0 || componentIndex >= components.Length || components[componentIndex] == null)
                    throw new ConstraintSourceToolException("The exact constraint component selector did not resolve.");
                component = components[componentIndex];
            }
            var componentGlobalId = StableGlobalId(component, "constraint component");
            var componentId = ComputeComponentId(
                scene.Guid,
                componentGlobalId,
                normalizedHostPath,
                componentTypeName,
                componentIndex
            );
            var targetIds = approval?["targetSourceObjectIds"] as JArray;
            if (approval != null && targetIds?.Count != requestedSources.Count)
                throw new VRCForgeTargetChangedException("The requested constraint sources have no matching preview identities.");
            var observed = approval?["previewSources"] as JArray;
            if (observed != null)
            {
                for (var i = 0; i < observed.Count; i++)
                {
                    var idText = (string)observed[i]["sourceObjectId"];
                    var source = GlobalObjectId.TryParse(idText, out var originalId)
                        ? GlobalObjectId.GlobalObjectIdentifierToObjectSlow(originalId) as Transform : null;
                    if (source == null || (sameLoad && source.GetInstanceID() != (int?)instances["previewBeforeIds"][i]))
                        throw DeletedPreviewObject(scene, (string)observed[i]["previewSourcePath"], typeof(Transform), 0, source != null);
                }
            }
            var targetIndex = 0;
            var plan = TypedStructuredListCore.BuildPlan(
                component,
                StructuredSchemaId,
                requestedSources,
                (rawPath, requiredType) =>
                {
                    var sourcePath = NormalizeHierarchyPath(rawPath, "sourcePath");
                    if (targetIds != null)
                    {
                        var transform = GlobalObjectId.TryParse((string)targetIds[targetIndex], out var id)
                            ? GlobalObjectId.GlobalObjectIdentifierToObjectSlow(id) as Transform : null;
                        if (sameLoad && transform?.GetInstanceID() != (int?)instances["previewTargetIds"][targetIndex])
                            throw DeletedPreviewObject(scene, sourcePath, typeof(Transform), 0, transform != null);
                        targetIndex++;
                        if (transform == null || transform.gameObject.scene != scene.Scene)
                            throw new VRCForgeTargetChangedException("A requested constraint source was replaced or removed.");
                        return transform;
                    }
                    var sourceObject = SceneObjectCopyCore.ResolveUniqueGameObject(
                        scene.Scene,
                        sourcePath,
                        "constraint source"
                    );
                    if (requiredType != typeof(Transform))
                    {
                        throw new ConstraintSourceToolException("Constraint source compatibility type changed.");
                    }
                    return sourceObject.transform;
                }
            );
            var beforeSources = BuildEvidenceSources(scene, plan.Before);
            if (approval != null)
            {
                if (observed?.Count != beforeSources.Count || beforeSources.Where((source, i) =>
                    source.SourceObjectId != (string)observed[i]["sourceObjectId"]
                    || source.Weight != (float?)observed[i]["weight"]).Any())
                    throw new VRCForgeTargetChangedException("The constraint source identities, order or weights changed after preview.");
            }
            var targetSources = BuildEvidenceSources(scene, plan.Target);
            var beforeDigest = ComputeSourcesDigest(beforeSources);
            var targetDigest = ComputeSourcesDigest(targetSources);

            return new ConstraintSourceSnapshot
            {
                Scene = scene,
                GameObjectPath = normalizedHostPath,
                ConstraintKind = constraintKind,
                ComponentType = componentTypeName,
                ComponentIndex = componentIndex,
                Component = component,
                ComponentId = componentId,
                ComponentGlobalId = componentGlobalId,
                Plan = plan,
                BeforeSources = beforeSources,
                TargetSources = targetSources,
                BeforeSourcesDigest = beforeDigest,
                TargetSourcesDigest = targetDigest,
                WouldChange = !TypedStructuredListCore.ElementsEqual(
                    plan.Schema,
                    plan.Before,
                    plan.Target
                )
            };
        }

        private static void ValidateExpected(JObject parameters, ConstraintSourceSnapshot snapshot)
        {
            var expectedProjectPath = (parameters["expectedProjectPath"]?.ToString() ?? string.Empty).Trim();
            if (!string.IsNullOrEmpty(expectedProjectPath) && !MatchesCurrentProject(expectedProjectPath))
                throw new VRCForgeTargetChangedException("Constraint target project changed before execution.");
            var expectedScenePath = (parameters["expectedScenePath"]?.ToString() ?? string.Empty).Trim();
            if (!string.IsNullOrEmpty(expectedScenePath) && expectedScenePath != snapshot.Scene.Path)
                throw new VRCForgeTargetChangedException("Constraint target scene path changed before execution.");
            var expectedSceneGuid = (parameters["expectedSceneGuid"]?.ToString() ?? string.Empty).Trim();
            if (!string.IsNullOrEmpty(expectedSceneGuid) && !string.Equals(expectedSceneGuid, snapshot.Scene.Guid, StringComparison.OrdinalIgnoreCase))
                throw new VRCForgeTargetChangedException("Constraint target scene GUID changed before execution.");
            if (snapshot.Scene.IsUntitled && parameters["expectedSceneHandle"] != null
                && parameters["expectedSceneHandle"].Type != JTokenType.Null
                && ReadNonZeroInt(parameters, "expectedSceneHandle") != snapshot.Scene.Handle)
                throw new VRCForgeTargetChangedException("Constraint target scene handle changed before execution.");
            var expectedGameObjectPath = (parameters["expectedGameObjectPath"]?.ToString() ?? string.Empty).Trim();
            if (!string.IsNullOrEmpty(expectedGameObjectPath) && expectedGameObjectPath != snapshot.GameObjectPath)
                throw new VRCForgeTargetChangedException("Constraint target GameObject changed before execution.");
            var expectedConstraintKind = (parameters["expectedConstraintKind"]?.ToString() ?? string.Empty).Trim();
            if (!string.IsNullOrEmpty(expectedConstraintKind) && expectedConstraintKind != snapshot.ConstraintKind)
                throw new VRCForgeTargetChangedException("Constraint kind changed before execution.");
            var expectedComponentType = (parameters["expectedComponentType"]?.ToString() ?? string.Empty).Trim();
            if (!string.IsNullOrEmpty(expectedComponentType) && expectedComponentType != snapshot.ComponentType)
                throw new VRCForgeTargetChangedException("Constraint component type changed before execution.");
            if (parameters["expectedComponentIndex"] != null
                && parameters["expectedComponentIndex"].Type != JTokenType.Null
                && ReadBoundedInt(parameters, "expectedComponentIndex", 0, 31) != snapshot.ComponentIndex)
                throw new VRCForgeTargetChangedException("Constraint component index changed before execution.");
            var expectedComponentId = (parameters["expectedComponentId"]?.ToString() ?? string.Empty).Trim();
            if (!string.IsNullOrEmpty(expectedComponentId) && expectedComponentId != snapshot.ComponentId)
                throw new VRCForgeTargetChangedException("Constraint component ID changed before execution.");
            var expectedComponentGlobalId = (parameters["expectedComponentGlobalId"]?.ToString() ?? string.Empty).Trim();
            if (!string.IsNullOrEmpty(expectedComponentGlobalId) && expectedComponentGlobalId != snapshot.ComponentGlobalId)
                throw new VRCForgeTargetChangedException("Constraint component GlobalObjectId changed before execution.");
        }

        private static object Success(
            ConstraintSourceSnapshot before,
            ConstraintSourceSnapshot after,
            bool preview,
            bool changed,
            bool saved,
            string journalEntryId = "")
        {
            var message = preview
                ? "Constraint source preview completed."
                : (changed
                    ? "Constraint source operation applied in memory (" + SceneObjectCopyCore.SceneNotSavedNotice + ")."
                    : "Constraint source operation verified (no changes).");
            return VRCForgeToolResult.Completed(
                message,
                new
                {
                    schema = ResultSchema,
                    ok = true,
                    preview,
                    verified = true,
                    changed,
                    saved = false,
                    sceneSaved = false,
                    inMemoryReadback = !preview && changed,
                    readbackVerified = !preview && changed,
                    persistedReadback = false,
                    persistenceState = preview ? "preview" : (changed ? "in_memory" : "no_op"),
                    sceneSaveNotice = !preview && changed ? SceneObjectCopyCore.SceneNotSavedNotice : string.Empty,
                    sceneMutationJournalId = journalEntryId ?? string.Empty,
                    coreInstanceId = !preview && changed ? SceneMutationJournal.EffectiveInstanceId : string.Empty,
                    wouldChange = before.WouldChange,
                    projectPath = CurrentProjectPath(),
                    scenePath = before.Scene.Path,
                    sceneGuid = before.Scene.Guid,
                    sceneHandle = before.Scene.Handle,
                    previewInstances = new
                    {
                        previewEditorSession = EditorAnalyticsSessionInfo.id.ToString(),
                        previewSceneHandle = before.Scene.Handle,
                        previewComponentId = before.Component.GetInstanceID(),
                        previewBeforeIds = before.BeforeSources.Select(item => item.InstanceId).ToArray(),
                        previewTargetIds = before.TargetSources.Select(item => item.InstanceId).ToArray()
                    },
                    sceneFileVersion = before.Scene.FileVersion,
                    sceneFileDigestBefore = before.Scene.FileDigest,
                    sceneFileDigestAfter = after.Scene.FileDigest,
                    sceneFileIdentity = before.Scene.FileIdentity,
                    sceneFileLinkCount = 1,
                    sceneFileIdentityAfter = after.Scene.FileIdentity,
                    sceneMetaDigestBefore = before.Scene.MetaDigest,
                    sceneMetaDigestAfter = after.Scene.MetaDigest,
                    sceneMetaIdentity = before.Scene.MetaIdentity,
                    sceneMetaLinkCount = 1,
                    sceneMetaIdentityAfter = after.Scene.MetaIdentity,
                    sceneDirtyBefore = before.Scene.Dirty,
                    sceneDirtyAfter = after.Scene.Scene.isDirty,
                    gameObjectPath = before.GameObjectPath,
                    constraintKind = before.ConstraintKind,
                    componentType = before.ComponentType,
                    componentIndex = before.ComponentIndex,
                    componentId = before.ComponentId,
                    componentGlobalId = before.ComponentGlobalId,
                    beforeSources = before.BeforeSources.Select(item => item.ToPayload()).ToArray(),
                    targetSources = before.TargetSources.Select(item => item.ToPayload()).ToArray(),
                    beforeSourcesDigest = before.BeforeSourcesDigest,
                    targetSourcesDigest = before.TargetSourcesDigest,
                    sourcesDigestSchema = SourcesDigestSchema,
                    cleanupRequired = false,
                    checkpointRestoreRequired = false
                }
            );
        }

        private static List<ConstraintSourceEvidence> BuildEvidenceSources(
            SavedSceneSnapshot scene,
            IReadOnlyList<StructuredListElementValue> logicalSources)
        {
            var result = new List<ConstraintSourceEvidence>();
            var seenPaths = new HashSet<string>(StringComparer.Ordinal);
            var seenIds = new HashSet<string>(StringComparer.Ordinal);
            foreach (var logical in logicalSources)
            {
                object sourceValue;
                object weightValue;
                if (!logical.Values.TryGetValue("sourcePath", out sourceValue)
                    || !logical.Values.TryGetValue("weight", out weightValue))
                {
                    throw new ConstraintSourceToolException("Constraint source schema projection is incomplete.");
                }
                var transform = sourceValue as Transform;
                if (transform == null || transform.gameObject.scene.handle != scene.Handle)
                {
                    throw new ConstraintSourceToolException("Constraint source reference is null or outside the saved scene.");
                }
                var path = SceneObjectCopyCore.GetHierarchyPath(transform);
                var unique = SceneObjectCopyCore.ResolveUniqueGameObject(
                    scene.Scene,
                    path,
                    "constraint source readback"
                );
                if (!ReferenceEquals(unique.transform, transform))
                {
                    throw new ConstraintSourceToolException("Constraint source hierarchy identity is ambiguous.");
                }
                var objectId = StableGlobalId(transform, "constraint source");
                var weight = Convert.ToSingle(weightValue, CultureInfo.InvariantCulture);
                if (float.IsNaN(weight) || float.IsInfinity(weight) || weight < 0f || weight > 1f)
                {
                    throw new ConstraintSourceToolException("Constraint source weight is out of range.");
                }
                if (!seenPaths.Add(path) || !seenIds.Add(objectId))
                {
                    throw new ConstraintSourceToolException("Constraint source identities must be unique.");
                }
                result.Add(new ConstraintSourceEvidence
                {
                    SourcePath = path,
                    SourceObjectId = objectId,
                    InstanceId = transform.GetInstanceID(),
                    Weight = weight,
                    WeightBits = FloatBits(weight)
                });
            }
            return result;
        }

        private static string ComputeSourcesDigest(IReadOnlyList<ConstraintSourceEvidence> sources)
        {
            var value = new StringBuilder();
            AppendDigestField(value, SourcesDigestSchema);
            AppendDigestField(value, sources.Count.ToString(CultureInfo.InvariantCulture));
            foreach (var source in sources)
            {
                AppendDigestField(value, source.SourcePath);
                AppendDigestField(value, source.SourceObjectId);
                AppendDigestField(value, source.WeightBits);
            }
            return Sha256(value.ToString());
        }

        private static string ComputeComponentId(
            string sceneGuid,
            string componentGlobalId,
            string gameObjectPath,
            string componentType,
            int componentIndex)
        {
            var value = new StringBuilder();
            AppendDigestField(value, ComponentDigestSchema);
            AppendDigestField(value, sceneGuid);
            AppendDigestField(value, componentGlobalId);
            AppendDigestField(value, gameObjectPath);
            AppendDigestField(value, componentType);
            AppendDigestField(value, componentIndex.ToString(CultureInfo.InvariantCulture));
            return Sha256(value.ToString());
        }

        private static StructuredListSchema BuildCompatibilitySchema()
        {
            return new StructuredListSchema
            {
                Id = StructuredSchemaId,
                ComponentTypeNames = new HashSet<string>(ComponentTypes.Values, StringComparer.Ordinal),
                ComponentAssemblyName = "VRC.SDK3.Dynamics.Constraint",
                ComponentAssemblyVersion = "1.0.0.0",
                ComponentAssemblyPublicKeyToken = string.Empty,
                ListMemberName = "Sources",
                ListTypeName = "VRC.Dynamics.VRCConstraintSourceKeyableList",
                ElementTypeName = "VRC.Dynamics.VRCConstraintSource",
                AssemblyName = "VRC.Dynamics",
                AssemblyVersion = "1.0.0.0",
                AssemblyPublicKeyToken = string.Empty,
                MaximumItems = MaximumSources,
                RequireUniqueObjectReferences = true,
                Fields = new List<StructuredFieldSchema>
                {
                    new StructuredFieldSchema
                    {
                        RequestKey = "sourcePath",
                        MemberName = "SourceTransform",
                        Kind = StructuredValueKind.ObjectReference,
                        ObjectTypeName = "UnityEngine.Transform",
                        AllowNull = false
                    },
                    new StructuredFieldSchema
                    {
                        RequestKey = "weight",
                        MemberName = "Weight",
                        Kind = StructuredValueKind.BoundedSingle,
                        Minimum = 0f,
                        Maximum = 1f
                    }
                },
                ManagedElementFactory = CreateDefaultElement,
                CollectionFactory = CreateKeyableList,
                FixedSlotCount = 16,
                TotalLengthRelativePath = "totalLength",
                FixedSlotPrefix = "source",
                OverflowListRelativePath = "overflowList"
            };
        }

        private static object CreateDefaultElement(Type elementType)
        {
            var method = elementType.GetMethod(
                "CreateDefault",
                BindingFlags.Public | BindingFlags.Static,
                null,
                Type.EmptyTypes,
                null
            );
            if (method == null || method.ReturnType != elementType)
            {
                throw new ConstraintSourceToolException("Constraint source element factory is unsupported.");
            }
            return method.Invoke(null, null);
        }

        private static object CreateKeyableList(
            Type listType,
            Type elementType,
            IReadOnlyList<object> elements)
        {
            var genericListType = typeof(List<>).MakeGenericType(elementType);
            var genericList = Activator.CreateInstance(genericListType) as IList;
            if (genericList == null)
            {
                throw new ConstraintSourceToolException("Constraint source list staging is unavailable.");
            }
            foreach (var element in elements)
            {
                genericList.Add(element);
            }
            var genericIListType = typeof(IList<>).MakeGenericType(elementType);
            var constructors = listType.GetConstructors(BindingFlags.Public | BindingFlags.Instance)
                .Where(candidate =>
                {
                    var parameters = candidate.GetParameters();
                    return parameters.Length == 1 && parameters[0].ParameterType == genericIListType;
                })
                .ToList();
            if (constructors.Count != 1)
            {
                throw new ConstraintSourceToolException("Constraint source list constructor is unsupported.");
            }
            return constructors[0].Invoke(new object[] { genericList });
        }

        private static JArray ToRequestArray(IReadOnlyList<ConstraintSourceEvidence> sources)
        {
            return new JArray(sources.Select(source => new JObject
            {
                ["sourcePath"] = source.SourcePath,
                ["weight"] = source.Weight
            }));
        }

        private static void RejectUnknownRequestKeys(JObject parameters)
        {
            if (parameters.Properties().Any(property => !AllowedRequestKeys.Contains(property.Name)))
            {
                throw new ConstraintSourceToolException("Constraint source request contains unsupported fields.");
            }
        }

        private static string ReadConstraintKind(JObject parameters)
        {
            var value = ReadRequiredString(parameters, "constraintKind").ToLowerInvariant();
            if (!ComponentTypes.ContainsKey(value))
            {
                throw new ConstraintSourceToolException("constraintKind is unsupported.");
            }
            return value;
        }

        private static JArray ReadRequiredArray(JObject parameters, string key)
        {
            var token = parameters[key];
            var value = token as JArray;
            if (value == null || value.Count > MaximumSources)
            {
                throw new ConstraintSourceToolException(key + " must be a bounded array.");
            }
            return value;
        }

        private static string ReadRequiredString(JObject parameters, string key)
        {
            var token = parameters[key];
            if (token == null || token.Type != JTokenType.String)
            {
                throw new ConstraintSourceToolException(key + " is required.");
            }
            var value = token.ToString().Trim();
            if (string.IsNullOrWhiteSpace(value)
                || value.Length > 32768
                || value.Any(character => character < 32))
            {
                throw new ConstraintSourceToolException(key + " is invalid.");
            }
            return value;
        }

        private static int ReadBoundedInt(JObject parameters, string key, int minimum, int maximum)
        {
            var token = parameters[key];
            if (token == null || token.Type != JTokenType.Integer)
            {
                throw new ConstraintSourceToolException(key + " must be an integer.");
            }
            long raw;
            try
            {
                raw = token.Value<long>();
            }
            catch (Exception)
            {
                throw new ConstraintSourceToolException(key + " must be an integer.");
            }
            if (raw < minimum || raw > maximum)
            {
                throw new ConstraintSourceToolException(key + " is out of range.");
            }
            return (int)raw;
        }

        private static int ReadNonZeroInt(JObject parameters, string key)
        {
            var token = parameters[key];
            if (token == null || token.Type != JTokenType.Integer)
            {
                throw new ConstraintSourceToolException(key + " must be an integer.");
            }
            long raw;
            try
            {
                raw = token.Value<long>();
            }
            catch (Exception)
            {
                throw new ConstraintSourceToolException(key + " must be an integer.");
            }
            if (raw == 0 || raw < int.MinValue || raw > int.MaxValue)
            {
                throw new ConstraintSourceToolException(key + " is invalid.");
            }
            return (int)raw;
        }

        private static bool ReadOptionalBool(JObject parameters, string key, bool fallback)
        {
            var token = parameters[key];
            if (token == null)
            {
                return fallback;
            }
            if (token.Type != JTokenType.Boolean)
            {
                throw new ConstraintSourceToolException(key + " must be a boolean.");
            }
            return token.Value<bool>();
        }

        private static string NormalizeHierarchyPath(string raw, string label)
        {
            var value = (raw ?? string.Empty).Trim();
            var segments = value.Split('/');
            if (string.IsNullOrWhiteSpace(value)
                || value.Length > 2048
                || value.StartsWith("/", StringComparison.Ordinal)
                || value.EndsWith("/", StringComparison.Ordinal)
                || value.Contains("\\")
                || segments.Any(segment => string.IsNullOrWhiteSpace(segment)
                    || segment == "."
                    || segment == ".."))
            {
                throw new ConstraintSourceToolException(label + " is invalid.");
            }
            return string.Join("/", segments);
        }

        private static Type ResolveExactType(string fullName)
        {
            var matches = AppDomain.CurrentDomain.GetAssemblies()
                .Select(assembly => assembly.GetType(fullName, false, false))
                .Where(type => type != null)
                .Distinct()
                .ToList();
            if (matches.Count != 1)
            {
                throw new ConstraintSourceToolException("Constraint compatibility type is missing or ambiguous.");
            }
            return matches[0];
        }

        private static string StableGlobalId(UnityEngine.Object target, string label)
        {
            var id = GlobalObjectId.GetGlobalObjectIdSlow(target);
            if (id.identifierType == 0)
            {
                throw new ConstraintSourceToolException("A stable " + label + " identity is unavailable.");
            }
            return id.ToString();
        }

        private static string FloatBits(float value)
        {
            var bytes = BitConverter.GetBytes(value);
            if (BitConverter.IsLittleEndian)
            {
                Array.Reverse(bytes);
            }
            return BitConverter.ToString(bytes).Replace("-", string.Empty).ToLowerInvariant();
        }

        private static void AppendDigestField(StringBuilder target, string value)
        {
            var text = value ?? string.Empty;
            target.Append(text.Length.ToString(CultureInfo.InvariantCulture));
            target.Append(':');
            target.Append(text);
        }

        private static string Sha256(string value)
        {
            using (var sha256 = SHA256.Create())
            {
                return BitConverter.ToString(sha256.ComputeHash(Encoding.UTF8.GetBytes(value)))
                    .Replace("-", string.Empty)
                    .ToLowerInvariant();
            }
        }

        private static bool MatchesCurrentProject(string expectedProjectPath)
        {
            if (string.IsNullOrWhiteSpace(expectedProjectPath) || !Path.IsPathRooted(expectedProjectPath))
            {
                return false;
            }
            string expected;
            try
            {
                expected = Path.GetFullPath(expectedProjectPath)
                    .TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar);
            }
            catch (Exception)
            {
                return false;
            }
            return string.Equals(expected, CurrentProjectPath(), PathComparison());
        }

        private static string CurrentProjectPath()
        {
            return Path.GetFullPath(Path.Combine(Application.dataPath, ".."))
                .TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar);
        }

        private static StringComparison PathComparison()
        {
            return Application.platform == RuntimePlatform.WindowsEditor
                ? StringComparison.OrdinalIgnoreCase
                : StringComparison.Ordinal;
        }

        private sealed class ConstraintSourceToolException : InvalidOperationException
        {
            internal ConstraintSourceToolException(string message)
                : base(message)
            {
            }
        }

        private sealed class ConstraintSourceSnapshot
        {
            internal SavedSceneSnapshot Scene;
            internal string GameObjectPath = string.Empty;
            internal string ConstraintKind = string.Empty;
            internal string ComponentType = string.Empty;
            internal int ComponentIndex;
            internal Component Component;
            internal string ComponentId = string.Empty;
            internal string ComponentGlobalId = string.Empty;
            internal StructuredListPlan Plan;
            internal List<ConstraintSourceEvidence> BeforeSources = new List<ConstraintSourceEvidence>();
            internal List<ConstraintSourceEvidence> TargetSources = new List<ConstraintSourceEvidence>();
            internal string BeforeSourcesDigest = string.Empty;
            internal string TargetSourcesDigest = string.Empty;
            internal bool WouldChange;
        }

        private sealed class ConstraintSourceEvidence
        {
            internal string SourcePath = string.Empty;
            internal int InstanceId;
            internal string SourceObjectId = string.Empty;
            internal float Weight;
            internal string WeightBits = string.Empty;

            internal object ToPayload()
            {
                return new
                {
                    sourcePath = SourcePath,
                    sourceObjectId = SourceObjectId,
                    weight = Weight,
                    weightBits = WeightBits
                };
            }
        }
    }
}
