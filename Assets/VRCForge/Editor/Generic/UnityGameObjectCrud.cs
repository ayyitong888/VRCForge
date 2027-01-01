using System;
using System.Collections.Generic;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.SceneManagement;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    // ------------------------------------------------------------------
    // Generic Unity GameObject CRUD layer (v0.5, second cut).
    //
    // Six MCP tools. Hierarchy resolution / path helpers are reused from
    // ComponentCrudCore (same assembly), so this stays reflection-based and
    // never hard-references Modular Avatar / VRChat SDK assemblies:
    //   vrc_get_gameobject      (read)
    //   vrc_create_gameobject   (write, Undo-registered)
    //   vrc_rename_gameobject   (write, Undo-registered)
    //   vrc_reparent_gameobject (write, Undo-registered)
    //   vrc_delete_gameobject   (write, Undo-registered)
    //   vrc_set_gameobject_active (write, Undo-registered)
    //
    // Every write tool registers a Unity Undo entry so the checkpoint timeline
    // (bound to Undo) can roll it back, and supports a preview mode that reports
    // what *would* change without mutating, feeding the per-action approval card.
    // ------------------------------------------------------------------

    [VRCForgeCommand(
        toolId: "vrc_get_gameobject",
        Summary = "When to use: read a GameObject, its hierarchy, component identities and optionally Unity help URLs. When NOT to use: do not modify objects or open links. Negative example: reading help does not verify the linked page.",
        Access = VRCForgeCommandAccess.ReadOnly
    )]
    public static class GetGameObjectTool
    {
        public const string ToolName = "vrc_get_gameobject";

        public class GetGameObjectParameters
        {
            [VRCForgeInput("Exact scene path.", IsRequired = false)] public string scenePath { get; set; }
            [VRCForgeInput("Exact GameObject ID.", IsRequired = false)] public string globalObjectId { get; set; }
            [VRCForgeInput("Full hierarchy path or unique name of the GameObject.", IsRequired = false)]
            public string gameObjectPath { get; set; } = "";

            [VRCForgeInput("Include Unity documentation links for these component instances without opening them.", IsRequired = false)]
            public bool includeComponentHelp { get; set; }
        }

        private static JObject ComponentHelp(Component component)
        {
            try
            {
                var url = Help.GetHelpURLForObject(component);
                if (Uri.TryCreate(url, UriKind.Absolute, out var uri) && uri.IsWellFormedOriginalString()
                    && (uri.Scheme == Uri.UriSchemeHttps || uri.Scheme == Uri.UriSchemeHttp)
                    && uri.UserInfo.Length == 0)
                {
                    // Unity can wrap a local help topic in a web redirect, e.g. /C:/... .
                    var topic = Uri.UnescapeDataString(uri.AbsolutePath.Substring(1));
                    if (System.IO.Path.IsPathRooted(topic) || Uri.TryCreate(topic, UriKind.Absolute, out _))
                        return new JObject { ["kind"] = "none" };
                    // Unity may return a named redirect even for scripts without an author URL.
                    var generic = (uri.Host == "docs.unity3d.com" || uri.Host == "docs-redirects.unity.com")
                        && uri.AbsolutePath.EndsWith("/ScriptReference/MonoBehaviour.html", StringComparison.OrdinalIgnoreCase);
                    var kind = generic ? "generic" : component.GetType().IsDefined(typeof(HelpURLAttribute), true)
                        ? "author" : "unity";
                    return new JObject { ["kind"] = kind, ["url"] = url };
                }
            }
            catch (Exception)
            {
                // Optional documentation must not suppress the object read or expose a local path.
                return new JObject { ["kind"] = "unavailable" };
            }
            return new JObject { ["kind"] = "none" };
        }

        public static object HandleCommand(JObject @params)
        {
            var p = (@params ?? new JObject()).ToObject<GetGameObjectParameters>() ?? new GetGameObjectParameters();
            try
            {
                var go = ComponentCrudCore.ResolveGameObject(p.gameObjectPath, p.scenePath, p.globalObjectId, allowComponentId: false);
                EngramJournal.ObserveRoots(new[] { go });
                var t = go.transform;

                var children = new List<object>();
                for (var i = 0; i < t.childCount; i++)
                {
                    var child = t.GetChild(i);
                    children.Add(new
                    {
                        name = child.name,
                        globalObjectId = GlobalObjectId.GetGlobalObjectIdSlow(child.gameObject).ToString(),
                        gameObjectPath = ComponentCrudCore.GetHierarchyPath(child),
                        activeSelf = child.gameObject.activeSelf
                    });
                }

                var componentInstances = go.GetComponents<Component>()
                    .Where(c => c != null)
                    .ToArray();
                var components = componentInstances
                    .Select(c => c.GetType().FullName ?? c.GetType().Name)
                    .ToArray();
                var componentIdentities = componentInstances
                    .Select(component =>
                    {
                        var identity = new
                        {
                            globalObjectId = GlobalObjectId.GetGlobalObjectIdSlow(component).ToString(),
                            type = component.GetType().FullName ?? component.GetType().Name,
                            componentIndex = Array.FindIndex(
                                go.GetComponents(component.GetType()),
                                candidate => ReferenceEquals(candidate, component))
                        };
                        if (!p.includeComponentHelp) return (object)identity;
                        var row = JObject.FromObject(identity);
                        row["help"] = ComponentHelp(component);
                        return row;
                    })
                    .ToArray();

                var payload = new
                {
                    gameObjectPath = ComponentCrudCore.GetHierarchyPath(t),
                    globalObjectId = GlobalObjectId.GetGlobalObjectIdSlow(go).ToString(),
                    name = go.name,
                    activeSelf = go.activeSelf,
                    activeInHierarchy = go.activeInHierarchy,
                    tag = go.tag,
                    layer = go.layer,
                    layerName = LayerMask.LayerToName(go.layer),
                    isStatic = go.isStatic,
                    sceneName = go.scene.IsValid() ? go.scene.name : null,
                    scenePath = go.scene.IsValid() ? go.scene.path : null,
                    hierarchyPathCount = go.scene.IsValid()
                        ? AssetPrefabCore.CountHierarchyPath(ComponentCrudCore.GetHierarchyPath(t), go.scene.handle)
                        : 0,
                    parentPath = t.parent != null ? ComponentCrudCore.GetHierarchyPath(t.parent) : null,
                    siblingIndex = t.GetSiblingIndex(),
                    childCount = t.childCount,
                    componentCount = components.Length,
                    components = components,
                    componentIdentities = componentIdentities,
                    children = children
                };

                return VRCForgeToolResult.Completed(
                    $"GameObject '{go.name}' at '{payload.gameObjectPath}' ({components.Length} component(s), {t.childCount} child(ren)).",
                    payload);
            }
            catch (ComponentCrudCore.GameObjectNotFoundException ex)
            {
                return VRCForgeToolResult.FailedWithCode(
                    "gameobject_not_found",
                    $"Get GameObject failed: {ex.Message}");
            }
            catch (Exception ex)
            {
                return VRCForgeToolResult.FailedWithException($"Get GameObject failed: {ex.Message}", ex);
            }
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_create_gameobject",
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "when-to-use: create an empty GameObject or primitive in memory with explicit approval. when-NOT-to-use: do not instantiate assets. Negative example: copy a prefab."
    )]
    public static class CreateGameObjectTool
    {
        public const string ToolName = "vrc_create_gameobject";

        public class CreateGameObjectParameters
        {
            [VRCForgeInput("Cube, Sphere, Capsule, Cylinder, Plane or Quad. Omit for empty.", IsRequired = false)]
            public string primitiveType { get; set; }

            [VRCForgeInput("Name for the new GameObject (default 'GameObject').", IsRequired = false)]
            public string name { get; set; } = "";

            [VRCForgeInput("Full hierarchy path or unique name of the parent GameObject. Empty creates at the active scene root.", IsRequired = false)]
            public string parentPath { get; set; } = "";

            [VRCForgeInput("If true, only report what would happen without mutating the scene (default false).", IsRequired = false)]
            public bool? preview { get; set; } = false;
        }

        public static object HandleCommand(JObject @params)
        {
            var p = (@params ?? new JObject()).ToObject<CreateGameObjectParameters>() ?? new CreateGameObjectParameters();
            var mutationStarted = false;
            var undoGroup = -1;
            SavedSceneSnapshot beforeScene = null;
            GameObject created = null;
            var createdPath = string.Empty;
            try
            {
                var primitive = default(PrimitiveType);
                if (p.primitiveType != null && (!Enum.TryParse(p.primitiveType, out primitive)
                    || !Enum.IsDefined(typeof(PrimitiveType), primitive) || primitive.ToString() != p.primitiveType))
                    return VRCForgeToolResult.Failed("Unknown primitiveType.");
                var name = SceneObjectCopyCore.NormalizeObjectName(
                    string.IsNullOrWhiteSpace(p.name) ? "GameObject" : p.name.Trim(),
                    "name");
                var parentPath = ComponentCrudCore.NormalizePath(p.parentPath);
                GameObject parent = null;
                if (!string.IsNullOrEmpty(parentPath))
                {
                    parent = ComponentCrudCore.ResolveGameObject(parentPath);
                }
                var resolvedParentPath = parent != null ? ComponentCrudCore.GetHierarchyPath(parent.transform) : null;
                var targetScene = parent != null ? parent.scene : SceneManager.GetActiveScene();

                if (p.preview ?? false)
                {
                    var previewPayload = new
                    {
                        action = "create_gameobject",
                        preview = true,
                        name,
                        p.primitiveType,
                        parentPath = resolvedParentPath
                    };
                    return VRCForgeToolResult.Completed(
                        parent != null
                            ? $"Preview: would create '{name}' under '{resolvedParentPath}'."
                            : $"Preview: would create '{name}' at the active scene root.",
                        previewPayload);
                }

                var blocked = SceneWritePreflight.CheckEditMode();
                if (blocked != null) return blocked;
                beforeScene = SceneObjectCopyCore.ResolveLoadedSceneSnapshot(targetScene, "target scene");
                createdPath = string.IsNullOrEmpty(resolvedParentPath)
                    ? name
                    : resolvedParentPath + "/" + name;
                if (AssetPrefabCore.CountHierarchyPath(createdPath, targetScene.handle) != 0)
                {
                    return VRCForgeToolResult.Failed("Create GameObject requires a unique destination hierarchy path.");
                }

                Undo.IncrementCurrentGroup();
                undoGroup = Undo.GetCurrentGroup();
                Undo.SetCurrentGroupName("VRCForge: Create GameObject");
                created = p.primitiveType == null ? new GameObject(name) : GameObject.CreatePrimitive(primitive);
                mutationStarted = true;
                Undo.RegisterCreatedObjectUndo(created, $"Create {name}");
                created.name = name;
                if (created.scene != targetScene)
                {
                    SceneManager.MoveGameObjectToScene(created, targetScene);
                }
                if (parent != null)
                {
                    Undo.SetTransformParent(created.transform, parent.transform, $"Create {name} under parent");
                }
                EditorUtility.SetDirty(created);
                Undo.FlushUndoRecordObjects();
                EditorSceneManager.MarkSceneDirty(targetScene);
                Undo.CollapseUndoOperations(undoGroup);

                var afterScene = SceneObjectCopyCore.ResolveLoadedSceneSnapshot(beforeScene.Scene, "target scene");
                var readback = SceneObjectCopyCore.ResolveUniqueGameObject(
                    afterScene.Scene,
                    createdPath,
                    "created object");
                if (!ReferenceEquals(readback, created)
                    || AssetPrefabCore.CountHierarchyPath(createdPath, afterScene.Handle) != 1
                    || afterScene.Guid != beforeScene.Guid
                    || afterScene.Handle != beforeScene.Handle)
                {
                    throw new InvalidOperationException("The created GameObject in-memory readback was not exact.");
                }
                var globalObjectId = GlobalObjectId.GetGlobalObjectIdSlow(readback);
                var filter = readback.GetComponent<MeshFilter>();
                var mesh = filter != null && filter.sharedMesh != null ? filter.sharedMesh.name : null;
                var renderer = readback.GetComponent<Renderer>();
                var journalEntryId = SceneMutationJournal.RecordCreatedGameObject(
                    ToolName,
                    "Create GameObject",
                    afterScene.Scene,
                    readback);
                var payload = new
                {
                    action = "create_gameobject",
                    preview = false,
                    name = readback.name,
                    p.primitiveType,
                    mesh,
                    renderer = renderer != null ? renderer.GetType().FullName : null,
                    colliders = readback.GetComponents<Collider>().Select(c => new {
                        type = c.GetType().FullName, globalObjectId = GlobalObjectId.GetGlobalObjectIdSlow(c).ToString()
                    }).ToArray(),
                    gameObjectPath = createdPath,
                    parentPath = resolvedParentPath,
                    instanceId = readback.GetInstanceID(),
                    globalObjectId = globalObjectId.ToString(),
                    scenePath = afterScene.Path,
                    sceneMutationJournalId = journalEntryId,
                    coreInstanceId = SceneMutationJournal.EffectiveInstanceId,
                    sceneSaved = false,
                    saved = false,
                    sceneDirty = afterScene.Scene.isDirty,
                    inMemoryReadback = true,
                    readbackVerified = true,
                    persistedReadback = false,
                    verified = true,
                    committed = true,
                    commitState = "committed",
                    persistenceState = "in_memory",
                    readbackState = "verified",
                    sceneSaveNotice = SceneObjectCopyCore.SceneNotSavedNotice,
                    note = SceneObjectCopyCore.SceneNotSavedNotice,
                    readback = new { persisted = false, inMemory = true, gameObjectPath = createdPath, globalObjectId = globalObjectId.ToString() }
                };
                return VRCForgeToolResult.Completed($"Created GameObject '{createdPath}'（{SceneObjectCopyCore.SceneNotSavedNotice}）.", payload);
            }
            catch (Exception ex)
            {
                var restored = !mutationStarted;
                try
                {
                    if (mutationStarted && beforeScene != null && undoGroup >= 0)
                    {
                        Undo.FlushUndoRecordObjects();
                        Undo.RevertAllDownToGroup(undoGroup);
                        var cleanup = SceneObjectCopyCore.ResolveLoadedSceneSnapshot(
                            beforeScene.Scene,
                            "restored target scene");
                        restored = cleanup.Guid == beforeScene.Guid
                            && cleanup.Handle == beforeScene.Handle
                            && AssetPrefabCore.CountHierarchyPath(createdPath, cleanup.Handle) == 0;
                    }
                }
                catch
                {
                    restored = false;
                }
                return VRCForgeToolResult.FailedWithException($"Create GameObject failed: {ex.Message}",
                    ex,
                    new
                    {
                        mutationStarted,
                        restored,
                        cleanupVerified = restored,
                        cleanupRequired = !restored,
                        checkpointRecoveryRequired = !restored,
                        operationState = restored ? "restored" : "checkpoint_restore_required"
                    });
            }
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_rename_gameobject",
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "when-to-use: rename one loaded scene GameObject selected by globalObjectId or by hierarchy path and scenePath; previews and Undo are supported. when-NOT-to-use: do not rename a project asset or guess among ambiguous scene objects. Negative example: do not rename every object named Body across loaded scenes."
    )]
    public static class RenameGameObjectTool
    {
        public const string ToolName = "vrc_rename_gameobject";

        public class RenameGameObjectParameters
        {
            [VRCForgeInput("Full hierarchy path or unique name of the target GameObject.", IsRequired = false)]
            public string gameObjectPath { get; set; } = "";

            [VRCForgeInput("Exact loaded scene asset path, for disambiguating hierarchy paths.", IsRequired = false)]
            public string scenePath { get; set; } = "";

            [VRCForgeInput("Exact loaded scene GlobalObjectId. The hierarchy path may be omitted.", IsRequired = false)]
            public string globalObjectId { get; set; } = "";

            [VRCForgeInput("New name for the GameObject.", IsRequired = true)]
            public string newName { get; set; } = "";

            [VRCForgeInput("If true, only report what would happen without mutating the scene (default false).", IsRequired = false)]
            public bool? preview { get; set; } = false;
        }

        public static object HandleCommand(JObject @params)
        {
            var p = (@params ?? new JObject()).ToObject<RenameGameObjectParameters>() ?? new RenameGameObjectParameters();
            var mutationStarted = false;
            var undoGroup = -1;
            SavedSceneSnapshot beforeScene = null;
            GameObject target = null;
            var oldName = string.Empty;
            try
            {
                if (string.IsNullOrWhiteSpace(p.newName))
                {
                    return VRCForgeToolResult.Failed("Rename requires a non-empty 'newName' argument.");
                }
                var newName = p.newName.Trim();

                target = ComponentCrudCore.ResolveGameObject(p.gameObjectPath, p.scenePath, p.globalObjectId);
                oldName = target.name;
                var oldPath = ComponentCrudCore.GetHierarchyPath(target.transform);

                if (p.preview ?? false)
                {
                    var previewPayload = new
                    {
                        action = "rename_gameobject",
                        preview = true,
                        mutationStarted = false,
                        mutationApplied = false,
                        committed = false,
                        commitState = "not_started",
                        oldName,
                        newName,
                        gameObjectPath = oldPath
                    };
                    return VRCForgeToolResult.Completed(
                        $"Preview: would rename '{oldPath}' to '{newName}'.",
                        previewPayload);
                }

                var blocked = SceneWritePreflight.CheckEditMode();
                if (blocked != null) return blocked;
                beforeScene = SceneObjectCopyCore.ResolveLoadedSceneSnapshot(target.scene, "target scene");
                Undo.IncrementCurrentGroup();
                undoGroup = Undo.GetCurrentGroup();
                Undo.SetCurrentGroupName("VRCForge: Rename GameObject");
                Undo.RecordObject(target, $"Rename {oldName}");
                target.name = newName;
                mutationStarted = true;
                EditorUtility.SetDirty(target);
                Undo.FlushUndoRecordObjects();
                EditorSceneManager.MarkSceneDirty(target.scene);
                Undo.CollapseUndoOperations(undoGroup);

                var newPath = ComponentCrudCore.GetHierarchyPath(target.transform);
                var afterScene = SceneObjectCopyCore.ResolveLoadedSceneSnapshot(beforeScene.Scene, "target scene");
                var readback = ComponentCrudCore.ResolveLiveGameObject(target.GetInstanceID(), afterScene);
                if (!ReferenceEquals(readback, target)
                    || readback.name != newName
                    || afterScene.Guid != beforeScene.Guid
                    || afterScene.Handle != beforeScene.Handle)
                {
                    throw new InvalidOperationException("The renamed GameObject in-memory readback was not exact.");
                }
                var journalEntryId = SceneMutationJournal.RecordGameObjectName(
                    ToolName,
                    "Rename GameObject",
                    afterScene.Scene,
                    readback,
                    oldName,
                    readback.name);
                var payload = new
                {
                    action = "rename_gameobject",
                    preview = false,
                    oldName,
                    newName = readback.name,
                    oldPath,
                    gameObjectPath = newPath,
                    scenePath = afterScene.Path,
                    sceneMutationJournalId = journalEntryId,
                    coreInstanceId = SceneMutationJournal.EffectiveInstanceId,
                    sceneSaved = false,
                    saved = false,
                    sceneDirty = afterScene.Scene.isDirty,
                    inMemoryReadback = true,
                    readbackVerified = true,
                    persistedReadback = false,
                    verified = true,
                    mutationStarted = true,
                    mutationApplied = true,
                    committed = true,
                    commitState = "committed",
                    persistenceState = "in_memory",
                    readbackState = "verified",
                    checkpointRecoveryRequired = false,
                    sceneSaveNotice = SceneObjectCopyCore.SceneNotSavedNotice,
                    note = SceneObjectCopyCore.SceneNotSavedNotice,
                    readback = new { persisted = false, inMemory = true, gameObjectPath = newPath, name = readback.name }
                };
                return VRCForgeToolResult.Completed($"Renamed '{oldName}' to '{readback.name}'（{SceneObjectCopyCore.SceneNotSavedNotice}）.", payload);
            }
            catch (ComponentCrudCore.GameObjectAmbiguousException ex)
            {
                return ComponentCrudCore.TargetLookupFailureResult(ex, true, "rename_gameobject", p.gameObjectPath, p.scenePath, p.globalObjectId);
            }
            catch (ComponentCrudCore.GameObjectNotFoundException ex)
            {
                return ComponentCrudCore.TargetLookupFailureResult(ex, true, "rename_gameobject", p.gameObjectPath, p.scenePath, p.globalObjectId);
            }
            catch (Exception ex)
            {
                var restored = !mutationStarted;
                try
                {
                    if (mutationStarted && target != null && beforeScene != null && undoGroup >= 0)
                    {
                        Undo.FlushUndoRecordObjects();
                        Undo.RevertAllDownToGroup(undoGroup);
                        var cleanup = SceneObjectCopyCore.ResolveLoadedSceneSnapshot(beforeScene.Scene, "restored target scene");
                        var restoredObject = ComponentCrudCore.ResolveLiveGameObject(target.GetInstanceID(), cleanup);
                        restored = ReferenceEquals(restoredObject, target)
                            && restoredObject.name == oldName
                            && cleanup.Guid == beforeScene.Guid
                            && cleanup.Handle == beforeScene.Handle;
                    }
                }
                catch
                {
                    restored = false;
                }
                return VRCForgeToolResult.FailedWithException($"Rename GameObject failed: {ex.Message}",
                    ex,
                    new
                {
                    mutationStarted,
                    restored,
                    cleanupVerified = restored,
                    cleanupRequired = !restored,
                    checkpointRecoveryRequired = !restored,
                    operationState = restored ? "restored" : "checkpoint_restore_required"
                });
            }
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_reparent_gameobject",
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "when-to-use: move one exact scene GameObject under an exact parent in the same scene, or set its zero-based siblingIndex. Use source globalObjectId and newParentGlobalObjectId for duplicate hierarchy paths. Omit the parent for scene root. when-NOT-to-use: do not move objects between scenes or create hierarchy cycles. Negative example: do not move an Avatar under its own child."
    )]
    public static class ReparentGameObjectTool
    {
        public const string ToolName = "vrc_reparent_gameobject";

        public class ReparentGameObjectParameters
        {
            [VRCForgeInput("Full hierarchy path or unique name of the GameObject to move.", IsRequired = false)]
            public string gameObjectPath { get; set; } = "";

            [VRCForgeInput("Exact loaded scene asset path, for disambiguating hierarchy paths.", IsRequired = false)]
            public string scenePath { get; set; } = "";

            [VRCForgeInput("Exact loaded scene GlobalObjectId. The hierarchy path may be omitted.", IsRequired = false)]
            public string globalObjectId { get; set; } = "";

            [VRCForgeInput("Full hierarchy path or unique name of the new parent. Empty moves the object to the scene root.", IsRequired = false)]
            public string newParentPath { get; set; } = "";

            [VRCForgeInput("Exact destination scene asset path. Defaults to the source scene; cross-scene reparenting is unsupported.", IsRequired = false)]
            public string newParentScenePath { get; set; } = "";

            [VRCForgeInput("Exact GlobalObjectId of the destination parent. The hierarchy path may be omitted.", IsRequired = false)]
            public string newParentGlobalObjectId { get; set; } = "";

            [VRCForgeInput("Keep the object's world position/rotation/scale (default true).", IsRequired = false)]
            public bool? worldPositionStays { get; set; } = true;

            [VRCForgeInput("Optional zero-based index among destination siblings. For sorting without changing animation paths, pass the current parent as newParentPath. Must be within the destination's final child range; omitted keeps existing reparent behavior.", IsRequired = false)]
            public int? siblingIndex { get; set; }

            [VRCForgeInput("If true, only report what would happen without mutating the scene (default false).", IsRequired = false)]
            public bool? preview { get; set; } = false;
        }

        public static object HandleCommand(JObject @params)
        {
            var p = (@params ?? new JObject()).ToObject<ReparentGameObjectParameters>() ?? new ReparentGameObjectParameters();
            var mutationStarted = false;
            var undoGroup = -1;
            var readbackFailure = false;
            SavedSceneSnapshot beforeScene = null;
            GameObject target = null;
            Transform oldParent = null;
            var oldParentPath = (string)null;
            var oldSiblingIndex = 0;
            var oldPath = string.Empty;
            var oldLocalPosition = Vector3.zero;
            var oldLocalRotation = Quaternion.identity;
            var oldLocalScale = Vector3.one;
            try
            {
                target = ComponentCrudCore.ResolveGameObject(p.gameObjectPath, p.scenePath, p.globalObjectId);
                oldParent = target.transform.parent;
                oldParentPath = oldParent != null ? ComponentCrudCore.GetHierarchyPath(oldParent) : null;
                oldSiblingIndex = target.transform.GetSiblingIndex();
                oldPath = ComponentCrudCore.GetHierarchyPath(target.transform);
                oldLocalPosition = target.transform.localPosition;
                oldLocalRotation = target.transform.localRotation;
                oldLocalScale = target.transform.localScale;

                var newParentPath = ComponentCrudCore.NormalizePath(p.newParentPath);
                var toRoot = string.IsNullOrEmpty(newParentPath) && string.IsNullOrWhiteSpace(p.newParentGlobalObjectId);
                if (toRoot && !string.IsNullOrWhiteSpace(p.newParentScenePath))
                    return VRCForgeToolResult.Failed("newParentScenePath requires newParentPath or newParentGlobalObjectId.");
                GameObject newParent = null;
                if (!toRoot)
                {
                    var parentScenePath = string.IsNullOrWhiteSpace(p.newParentScenePath) ? target.scene.path : p.newParentScenePath;
                    try
                    {
                        newParent = ComponentCrudCore.ResolveGameObject(newParentPath, parentScenePath, p.newParentGlobalObjectId);
                    }
                    catch (Exception ex) when (ex is ComponentCrudCore.GameObjectAmbiguousException || ex is ComponentCrudCore.GameObjectNotFoundException)
                    {
                        return ComponentCrudCore.TargetLookupFailureResult(ex, true, "reparent_gameobject_parent", newParentPath, parentScenePath, p.newParentGlobalObjectId);
                    }
                    if (newParent == target)
                    {
                        return VRCForgeToolResult.Failed("Cannot parent a GameObject to itself.");
                    }
                    if (newParent.transform.IsChildOf(target.transform))
                    {
                        return VRCForgeToolResult.Failed(
                            $"Cannot reparent '{target.name}' under its own descendant '{newParent.name}' (would create a cycle).");
                    }
                    if (newParent.scene.handle != target.scene.handle)
                    {
                        return VRCForgeToolResult.Failed(
                            "Cannot reparent a GameObject across loaded scenes; the target and new parent must share a scene.");
                    }
                }

                var prefabInstanceRoot = PrefabUtility.GetNearestPrefabInstanceRoot(target);
                if (prefabInstanceRoot != null && prefabInstanceRoot != target)
                {
                    return VRCForgeToolResult.FailedWithCode(
                        "prefab_instance_child_reparent_not_supported",
                        $"Cannot reparent '{oldPath}' because it is a child inside the prefab instance "
                            + $"'{ComponentCrudCore.GetHierarchyPath(prefabInstanceRoot.transform)}'. "
                            + "Duplicate the required hierarchy or explicitly unpack the prefab instance first.",
                        new
                        {
                            action = "reparent_gameobject",
                            gameObjectPath = oldPath,
                            prefabInstanceRootPath = ComponentCrudCore.GetHierarchyPath(prefabInstanceRoot.transform),
                            failureLayer = "unity_core_preflight",
                            blockingConstraint = "prefab_instance_child_reparent",
                            mutationStarted = false,
                            committed = false,
                            commitState = "not_started",
                            requestMayHaveCommitted = false,
                            checkpointRecoveryRequired = false
                        });
                }

                var worldPositionStays = p.worldPositionStays ?? true;
                var resolvedNewParentPath = newParent != null ? ComponentCrudCore.GetHierarchyPath(newParent.transform) : null;
                var resolvedNewParentId = newParent != null ? GlobalObjectId.GetGlobalObjectIdSlow(newParent).ToString() : null;
                var requestedSiblingIndex = p.siblingIndex;
                var destinationParent = newParent != null ? newParent.transform : null;
                var sameParent = oldParent == destinationParent;
                var destinationCount = toRoot ? target.scene.rootCount : destinationParent.childCount;
                var maxSiblingIndex = destinationCount - (sameParent ? 1 : 0);
                if (requestedSiblingIndex.HasValue
                    && (requestedSiblingIndex.Value < 0 || requestedSiblingIndex.Value > maxSiblingIndex))
                {
                    throw new InvalidOperationException($"siblingIndex must be between 0 and {maxSiblingIndex} for the destination parent.");
                }

                if (p.preview ?? false)
                {
                    var previewPayload = new
                    {
                        action = "reparent_gameobject",
                        preview = true,
                        mutationStarted = false,
                        mutationApplied = false,
                        committed = false,
                        commitState = "not_started",
                        gameObjectPath = oldPath,
                        oldParentPath,
                        newParentPath = resolvedNewParentPath,
                        newParentGlobalObjectId = resolvedNewParentId,
                        globalObjectId = GlobalObjectId.GetGlobalObjectIdSlow(target).ToString(),
                        worldPositionStays,
                        oldSiblingIndex,
                        requestedSiblingIndex
                    };
                    return VRCForgeToolResult.Completed(
                        toRoot
                            ? $"Preview: would move '{target.name}' to the scene root."
                            : $"Preview: would move '{target.name}' under '{resolvedNewParentPath}'.",
                        previewPayload);
                }

                var blocked = SceneWritePreflight.CheckEditMode();
                if (blocked != null) return blocked;
                beforeScene = SceneObjectCopyCore.ResolveLoadedSceneSnapshot(target.scene, "target scene");
                Undo.IncrementCurrentGroup();
                undoGroup = Undo.GetCurrentGroup();
                Undo.SetCurrentGroupName("VRCForge: Reparent GameObject");
                if (!sameParent || !requestedSiblingIndex.HasValue)
                {
                    mutationStarted = true;
                    Undo.SetTransformParent(target.transform, destinationParent, worldPositionStays, $"Reparent {target.name}");
                }
                if (requestedSiblingIndex.HasValue)
                {
                    mutationStarted = true;
                    Undo.SetSiblingIndex(target.transform, requestedSiblingIndex.Value, $"Reorder {target.name}");
                }
                var expectedSiblingIndex = target.transform.GetSiblingIndex();
                EditorUtility.SetDirty(target);
                Undo.FlushUndoRecordObjects();
                EditorSceneManager.MarkSceneDirty(target.scene);
                Undo.CollapseUndoOperations(undoGroup);

                var afterScene = SceneObjectCopyCore.ResolveLoadedSceneSnapshot(beforeScene.Scene, "target scene");
                var newPath = ComponentCrudCore.GetHierarchyPath(target.transform);
                var readback = ComponentCrudCore.ResolveLiveGameObject(target.GetInstanceID(), afterScene);
                var readbackParentPath = readback.transform.parent != null
                    ? ComponentCrudCore.GetHierarchyPath(readback.transform.parent)
                    : null;
                var readbackMismatches = new List<string>();
                if (!ReferenceEquals(readback, target))
                {
                    readbackMismatches.Add("object_reference_changed");
                }
                if (readback.transform.parent != destinationParent)
                {
                    readbackMismatches.Add("parent_path_mismatch");
                }
                if (readback.transform.GetSiblingIndex() != expectedSiblingIndex
                    || (requestedSiblingIndex.HasValue && readback.transform.GetSiblingIndex() != requestedSiblingIndex.Value))
                {
                    readbackMismatches.Add("sibling_index_mismatch");
                }
                if (afterScene.Guid != beforeScene.Guid)
                {
                    readbackMismatches.Add("scene_guid_changed");
                }
                if (afterScene.Handle != beforeScene.Handle)
                {
                    readbackMismatches.Add("scene_handle_changed");
                }
                if (readbackMismatches.Count > 0)
                {
                    readbackFailure = true;
                    throw new InvalidOperationException(
                        "The reparented GameObject in-memory readback was not exact. Mismatches: "
                        + string.Join(", ", readbackMismatches)
                        + ".");
                }
                var journalEntryId = SceneMutationJournal.RecordGameObjectParent(
                    ToolName,
                    "Reparent GameObject",
                    afterScene.Scene,
                    readback,
                    oldParent,
                    oldParentPath,
                    oldSiblingIndex,
                    oldLocalPosition,
                    oldLocalRotation,
                    oldLocalScale);
                var payload = new
                {
                    action = "reparent_gameobject",
                    preview = false,
                    gameObjectPath = newPath,
                    oldParentPath,
                    newParentPath = resolvedNewParentPath,
                    newParentGlobalObjectId = resolvedNewParentId,
                    globalObjectId = GlobalObjectId.GetGlobalObjectIdSlow(readback).ToString(),
                    worldPositionStays,
                    oldSiblingIndex,
                    requestedSiblingIndex,
                    siblingIndex = readback.transform.GetSiblingIndex(),
                    scenePath = afterScene.Path,
                    sceneMutationJournalId = journalEntryId,
                    coreInstanceId = SceneMutationJournal.EffectiveInstanceId,
                    sceneSaved = false,
                    saved = false,
                    sceneDirty = afterScene.Scene.isDirty,
                    inMemoryReadback = true,
                    readbackVerified = true,
                    persistedReadback = false,
                    verified = true,
                    mutationStarted = true,
                    mutationApplied = true,
                    committed = true,
                    commitState = "committed",
                    persistenceState = "in_memory",
                    readbackState = "verified",
                    checkpointRecoveryRequired = false,
                    sceneSaveNotice = SceneObjectCopyCore.SceneNotSavedNotice,
                    note = SceneObjectCopyCore.SceneNotSavedNotice,
                    readback = new { persisted = false, inMemory = true, gameObjectPath = newPath, siblingIndex = readback.transform.GetSiblingIndex() }
                };
                return VRCForgeToolResult.Completed(
                    (toRoot
                        ? $"Moved '{target.name}' to the scene root"
                        : $"Moved '{target.name}' under '{resolvedNewParentPath}'")
                    + $"（{SceneObjectCopyCore.SceneNotSavedNotice}）.",
                    payload);
            }
            catch (ComponentCrudCore.GameObjectAmbiguousException ex)
            {
                return ComponentCrudCore.TargetLookupFailureResult(ex, true, "reparent_gameobject", p.gameObjectPath, p.scenePath, p.globalObjectId);
            }
            catch (ComponentCrudCore.GameObjectNotFoundException ex)
            {
                return ComponentCrudCore.TargetLookupFailureResult(ex, true, "reparent_gameobject", p.gameObjectPath, p.scenePath, p.globalObjectId);
            }
            catch (Exception ex)
            {
                var restored = !mutationStarted;
                try
                {
                    if (mutationStarted && target != null && beforeScene != null && undoGroup >= 0)
                    {
                        Undo.FlushUndoRecordObjects();
                        Undo.RevertAllDownToGroup(undoGroup);
                        var cleanup = SceneObjectCopyCore.ResolveLoadedSceneSnapshot(beforeScene.Scene, "restored target scene");
                        var restoredObject = ComponentCrudCore.ResolveLiveGameObject(target.GetInstanceID(), cleanup);
                        restored = ReferenceEquals(restoredObject, target)
                            && restoredObject.transform.parent == oldParent
                            && restoredObject.transform.GetSiblingIndex() == oldSiblingIndex
                            && cleanup.Guid == beforeScene.Guid
                            && cleanup.Handle == beforeScene.Handle;
                    }
                }
                catch
                {
                    restored = false;
                }
                return VRCForgeToolResult.FailedWithException(readbackFailure ? "reparent_persisted_readback_mismatch" : "reparent_gameobject_failed",
                    $"Reparent GameObject failed: {ex.Message}",
                    ex,
                    new
                    {
                        mutationStarted,
                        restored,
                        cleanupVerified = restored,
                        cleanupRequired = !restored,
                        committed = restored ? (bool?)false : null,
                        commitState = restored ? "rolled_back" : "unknown",
                        requestMayHaveCommitted = !restored,
                        checkpointRecoveryRequired = !restored,
                        failureLayer = readbackFailure ? "unity_core_persisted_readback" : "unity_core_mutation",
                        operationState = restored ? "restored" : "checkpoint_restore_required"
                    });
            }
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_delete_gameobject",
        PreviewMode = VRCForgePreviewMode.Explicit,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "when-to-use: preview or delete one exact loaded scene GameObject and its children through approval, selected by globalObjectId or hierarchy path and scenePath. when-NOT-to-use: do not guess among ambiguous objects or delete project assets. Negative example: do not remove every object named Body in all loaded scenes."
    )]
    public static class DeleteGameObjectTool
    {
        public const string ToolName = "vrc_delete_gameobject";

        public class DeleteGameObjectParameters
        {
            [VRCForgeInput("Full hierarchy path or unique name of the GameObject to delete when globalObjectId is omitted.", IsRequired = false)]
            public string gameObjectPath { get; set; } = "";

            [VRCForgeInput("Exact GlobalObjectId of the GameObject to delete; use this for duplicate hierarchy names.", IsRequired = false)]
            public string globalObjectId { get; set; } = "";

            [VRCForgeInput("Exact loaded scene asset path, for disambiguating hierarchy paths.", IsRequired = false)]
            public string scenePath { get; set; } = "";

            [VRCForgeInput("If true, only report what would happen without mutating the scene (default false).", IsRequired = false)]
            public bool? preview { get; set; } = false;
        }

        public static object HandleCommand(JObject @params)
        {
            var p = (@params ?? new JObject()).ToObject<DeleteGameObjectParameters>() ?? new DeleteGameObjectParameters();
            var mutationStarted = false;
            var undoGroup = -1;
            SavedSceneSnapshot beforeScene = null;
            GameObject target = null;
            var canonicalPath = string.Empty;
            var targetGlobalObjectId = string.Empty;
            var targetInstanceId = 0;
            try
            {
                target = ComponentCrudCore.ResolveGameObject(p.gameObjectPath, p.scenePath, p.globalObjectId, allowComponentId: false);
                canonicalPath = ComponentCrudCore.GetHierarchyPath(target.transform);
                var goPath = canonicalPath;
                targetGlobalObjectId = GlobalObjectId.GetGlobalObjectIdSlow(target).ToString();
                var childCount = target.transform.childCount;
                var componentCount = target.GetComponents<Component>().Count(c => c != null);

                if (p.preview ?? false)
                {
                    var previewPayload = new
                    {
                        action = "delete_gameobject",
                        preview = true,
                        gameObjectPath = goPath,
                        globalObjectId = targetGlobalObjectId,
                        childCount,
                        componentCount
                    };
                    return VRCForgeToolResult.Completed(
                        $"Preview: would delete '{goPath}' ({childCount} child(ren), {componentCount} component(s)).",
                        previewPayload);
                }

                var blocked = SceneWritePreflight.CheckEditMode();
                if (blocked != null) return blocked;
                beforeScene = SceneObjectCopyCore.ResolveLoadedSceneSnapshot(target.scene, "target scene");
                targetInstanceId = target.GetInstanceID();
                var originalParent = target.transform.parent;
                var originalParentPath = originalParent != null ? ComponentCrudCore.GetHierarchyPath(originalParent) : string.Empty;
                var originalSiblingIndex = target.transform.GetSiblingIndex();
                var originalName = target.name;
                var originalActiveSelf = target.activeSelf;
                var originalLocalPos = target.transform.localPosition;
                var originalLocalRot = target.transform.localRotation;
                var originalLocalScale = target.transform.localScale;
                using (var journalSnapshot = SceneMutationJournal.CaptureHierarchySnapshot(target))
                {
                    Undo.IncrementCurrentGroup();
                    undoGroup = Undo.GetCurrentGroup();
                    Undo.SetCurrentGroupName("VRCForge: Delete GameObject");
                    Undo.DestroyObjectImmediate(target);
                    mutationStarted = true;
                    Undo.FlushUndoRecordObjects();
                    EditorSceneManager.MarkSceneDirty(beforeScene.Scene);
                    Undo.CollapseUndoOperations(undoGroup);

                    var afterScene = SceneObjectCopyCore.ResolveLoadedSceneSnapshot(beforeScene.Scene, "target scene");
                    bool deletedStillExists;
                    if (GlobalObjectId.TryParse(targetGlobalObjectId, out var persistedGlobalObjectId))
                    {
                        deletedStillExists = GlobalObjectId.GlobalObjectIdentifierToObjectSlow(persistedGlobalObjectId) != null;
                    }
                    else
                    {
                        deletedStillExists = target != null
                            || EditorUtility.InstanceIDToObject(targetInstanceId) != null
                            || ComponentCrudCore.EnumerateSceneGameObjects().Any(go =>
                                go.scene == afterScene.Scene
                                && string.Equals(ComponentCrudCore.GetHierarchyPath(go.transform), goPath, StringComparison.Ordinal));
                    }
                    if (deletedStillExists
                        || afterScene.Guid != beforeScene.Guid
                        || afterScene.Handle != beforeScene.Handle)
                    {
                        throw new InvalidOperationException("The deleted GameObject in-memory readback was not exact.");
                    }

                    var journalEntryId = SceneMutationJournal.RecordDeletedGameObject(
                        ToolName,
                        "Delete GameObject",
                        afterScene.Scene,
                        journalSnapshot,
                        originalParent,
                        originalParentPath,
                        originalSiblingIndex,
                        goPath,
                        originalName,
                        originalActiveSelf,
                        originalLocalPos,
                        originalLocalRot,
                        originalLocalScale);

                    var payload = new
                    {
                        action = "delete_gameobject",
                        preview = false,
                        gameObjectPath = goPath,
                        globalObjectId = targetGlobalObjectId,
                        childCount,
                        componentCount,
                        scenePath = afterScene.Path,
                        sceneMutationJournalId = journalEntryId,
                        coreInstanceId = SceneMutationJournal.EffectiveInstanceId,
                        sceneSaved = false,
                        saved = false,
                        sceneDirty = afterScene.Scene.isDirty,
                        inMemoryReadback = true,
                        readbackVerified = true,
                        persistedReadback = false,
                        verified = true,
                        committed = true,
                        commitState = "committed",
                        persistenceState = "in_memory",
                        readbackState = "verified",
                        sceneSaveNotice = SceneObjectCopyCore.SceneNotSavedNotice,
                        note = SceneObjectCopyCore.SceneNotSavedNotice,
                        readback = new { persisted = false, inMemory = true, gameObjectPath = goPath, deleted = true }
                    };
                    return VRCForgeToolResult.Completed($"Deleted '{goPath}'（{SceneObjectCopyCore.SceneNotSavedNotice}）.", payload);
                }
            }
            catch (Exception ex)
            {
                var restored = !mutationStarted;
                try
                {
                    if (mutationStarted && beforeScene != null && undoGroup >= 0)
                    {
                        Undo.FlushUndoRecordObjects();
                        Undo.RevertAllDownToGroup(undoGroup);
                        var cleanup = SceneObjectCopyCore.ResolveLoadedSceneSnapshot(beforeScene.Scene, "restored target scene");
                        GameObject restoredObject = null;
                        if (GlobalObjectId.TryParse(targetGlobalObjectId, out var restoredGlobalObjectId))
                        {
                            restoredObject = GlobalObjectId.GlobalObjectIdentifierToObjectSlow(restoredGlobalObjectId) as GameObject;
                        }
                        else if (targetInstanceId != 0)
                        {
                            restoredObject = EditorUtility.InstanceIDToObject(targetInstanceId) as GameObject
                                ?? ComponentCrudCore.EnumerateSceneGameObjects().FirstOrDefault(go =>
                                    go.scene == cleanup.Scene
                                    && string.Equals(ComponentCrudCore.GetHierarchyPath(go.transform), canonicalPath, StringComparison.Ordinal));
                        }
                        restored = restoredObject != null
                            && cleanup.Guid == beforeScene.Guid
                            && cleanup.Handle == beforeScene.Handle;
                    }
                }
                catch
                {
                    restored = false;
                }
                return VRCForgeToolResult.FailedWithException($"Delete GameObject failed: {ex.Message}",
                    ex,
                    new
                {
                    mutationStarted,
                    restored,
                    cleanupVerified = restored,
                    cleanupRequired = !restored,
                    checkpointRecoveryRequired = !restored,
                    operationState = restored ? "restored" : "checkpoint_restore_required"
                });
            }
        }
    }

    [VRCForgeCommand(toolId: "vrc_set_gameobject_layer", Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "when-to-use: change one scene object's layer through approval, retaining its checkpoint unless waived. when-NOT-to-use: do not edit global layers. Negative example: define a project layer.")]
    public static class SetGameObjectLayerTool
    {
        public const string ToolName = "vrc_set_gameobject_layer";
        public class Parameters
        {
            [VRCForgeInput("Exact object path.", IsRequired = false)] public string gameObjectPath { get; set; }
            [VRCForgeInput("Exact scene asset path.", IsRequired = false)] public string scenePath { get; set; }
            [VRCForgeInput("Exact GameObject ID.", IsRequired = false)] public string globalObjectId { get; set; }
            [VRCForgeInput("Layer index from 0 to 31.", IsRequired = true)] public int layer { get; set; }
            [VRCForgeInput("Describe only.", IsRequired = false)] public bool preview { get; set; }
        }

        public static object HandleCommand(JObject @params)
        {
            GameObject target = null;
            int group = -1, before = -1;
            const string label = "VRCForge: Set GameObject Layer";
            try
            {
                if (@params?["layer"]?.Type != JTokenType.Integer) return VRCForgeToolResult.Failed("An integer layer is required.");
                var p = @params.ToObject<Parameters>();
                if (p.layer < 0 || p.layer > 31) return VRCForgeToolResult.Failed("Layer must be 0 to 31.");
                target = ComponentCrudCore.ResolveGameObject(p.gameObjectPath, p.scenePath, p.globalObjectId);
                var path = ComponentCrudCore.GetHierarchyPath(target.transform);
                var id = GlobalObjectId.GetGlobalObjectIdSlow(target).ToString();
                before = target.layer;
                if (p.preview) return VRCForgeToolResult.Completed("Layer preview.", new {
                    preview = true, gameObjectPath = path, globalObjectId = id, oldLayer = before, newLayer = p.layer });
                var blocked = SceneWritePreflight.CheckEditMode();
                if (blocked != null) return blocked;
                var scene = SceneObjectCopyCore.ResolveLoadedSceneSnapshot(target.scene, "target scene");
                Undo.IncrementCurrentGroup();
                group = Undo.GetCurrentGroup();
                Undo.SetCurrentGroupName(label);
                Undo.RecordObject(target, label);
                target.layer = p.layer;
                if (PrefabUtility.IsPartOfPrefabInstance(target)) PrefabUtility.RecordPrefabInstancePropertyModifications(target);
                EditorUtility.SetDirty(target);
                Undo.FlushUndoRecordObjects();
                EditorSceneManager.MarkSceneDirty(target.scene);
                Undo.CollapseUndoOperations(group);
                var live = ComponentCrudCore.ResolveLiveGameObject(target.GetInstanceID(), scene);
                if (live != target || live.layer != p.layer) throw new InvalidOperationException("Layer readback failed.");
                var journal = SceneMutationJournal.RecordGameObjectLayer(ToolName, label, target.scene, target, before, live.layer);
                return VRCForgeToolResult.Completed("Layer read back in memory.", new {
                    action = "set_gameobject_layer", preview = false, gameObjectPath = path, globalObjectId = id,
                    oldLayer = before, newLayer = live.layer, layerName = LayerMask.LayerToName(live.layer),
                    scenePath = scene.Path, sceneGuid = scene.Guid, sceneHandle = scene.Handle,
                    sceneMutationJournalId = journal, coreInstanceId = SceneMutationJournal.EffectiveInstanceId,
                    sceneSaved = false, saved = false, sceneDirty = target.scene.isDirty, inMemoryReadback = true,
                    readbackVerified = true, persistedReadback = false, verified = true, committed = true,
                    commitState = "committed", persistenceState = "in_memory", readbackState = "verified",
                    readback = new { persisted = false, inMemory = true, gameObjectPath = path, globalObjectId = id, layer = live.layer }
                });
            }
            catch (Exception ex)
            {
                var restored = group < 0;
                if (group >= 0)
                {
                    try
                    {
                        Undo.FlushUndoRecordObjects();
                        Undo.RevertAllDownToGroup(group);
                        restored = target != null && target.layer == before;
                    }
                    catch { restored = false; }
                }
                return VRCForgeToolResult.FailedWithException("Set layer failed: " + ex.Message, ex, new {
                    mutationStarted = group >= 0, restored, cleanupVerified = restored, cleanupRequired = !restored,
                    checkpointRecoveryRequired = !restored, operationState = restored ? "restored" : "checkpoint_restore_required"
                });
            }
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_set_gameobject_active",
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "when-to-use: in Edit Mode, set one or a batch of exact loaded scene GameObjects' active-self states using globalObjectId or hierarchy path and scenePath (single Undo group, optional editModePreview); previews and Undo are supported. when-NOT-to-use: do not toggle unrelated objects or hide garments with SetActive(false) when testing MA Shape Changer / occluded body (use capture hideRendererPaths instead). Negative example: do not hide every Avatar body because one outfit covers it."
    )]
    public static class SetGameObjectActiveTool
    {
        public const string ToolName = "vrc_set_gameobject_active";

        public class SetGameObjectActiveParameters
        {
            [VRCForgeInput("Full hierarchy path or unique name of the target GameObject.", IsRequired = false)]
            public string gameObjectPath { get; set; } = "";

            [VRCForgeInput("Exact loaded scene asset path, for disambiguating hierarchy paths.", IsRequired = false)]
            public string scenePath { get; set; } = "";

            [VRCForgeInput("Exact loaded scene GlobalObjectId. The hierarchy path may be omitted.", IsRequired = false)]
            public string globalObjectId { get; set; } = "";

            [VRCForgeInput("Desired active-self state (true/false) for a single target.", IsRequired = false)]
            public bool? active { get; set; }

            [VRCForgeInput("Optional batch list of {gameObjectPath/globalObjectId/scenePath, active} entries executed in a single Undo group (1-64 items).", IsRequired = false)]
            public JArray items { get; set; }

            [VRCForgeInput("Mark this change as an edit-mode preview intended to be restored before saving.", IsRequired = false)]
            public bool? editModePreview { get; set; }

            [VRCForgeInput("If true, only report what would happen without mutating the scene (default false).", IsRequired = false)]
            public bool? preview { get; set; } = false;
        }

        private sealed class BatchActiveTarget
        {
            public GameObject Target;
            public string GameObjectPath;
            public string GlobalObjectId;
            public bool OriginalActive;
            public bool RequestedActive;
        }

        public static object HandleCommand(JObject @params)
        {
            var rawParams = @params ?? new JObject();
            if (rawParams["items"] != null)
            {
                return HandleBatchCommand(rawParams);
            }

            var p = rawParams.ToObject<SetGameObjectActiveParameters>() ?? new SetGameObjectActiveParameters();
            var mutationStarted = false;
            var undoGroup = -1;
            SavedSceneSnapshot beforeScene = null;
            GameObject target = null;
            var originalActive = false;
            try
            {
                if (rawParams["active"] == null || rawParams["active"].Type != JTokenType.Boolean)
                {
                    return VRCForgeToolResult.Failed("Set active requires an 'active' boolean argument.");
                }
                if (rawParams["editModePreview"] != null && rawParams["editModePreview"].Type != JTokenType.Boolean)
                {
                    return VRCForgeToolResult.Failed("editModePreview must be a boolean.");
                }
                var active = rawParams["active"].ToObject<bool>();
                var isEditModePreview = rawParams["editModePreview"]?.Value<bool>() ?? false;

                target = ComponentCrudCore.ResolveGameObject(p.gameObjectPath, p.scenePath, p.globalObjectId);
                var goPath = ComponentCrudCore.GetHierarchyPath(target.transform);
                var oldActive = target.activeSelf;
                originalActive = oldActive;

                if (p.preview ?? false)
                {
                    var previewPayload = new
                    {
                        action = "set_gameobject_active",
                        preview = true,
                        editModePreview = isEditModePreview,
                        gameObjectPath = goPath,
                        oldActive,
                        newActive = active
                    };
                    return VRCForgeToolResult.Completed(
                        $"Preview: would set '{goPath}' active-self {oldActive} -> {active}.",
                        previewPayload);
                }

                var targetScene = target.scene;
                var blocked = SceneWritePreflight.CheckEditMode();
                if (blocked != null) return blocked;
                beforeScene = SceneObjectCopyCore.ResolveLoadedSceneSnapshot(targetScene, "target scene");

                Undo.IncrementCurrentGroup();
                undoGroup = Undo.GetCurrentGroup();
                var groupName = isEditModePreview ? "VRCForge: Edit-Mode Visibility Preview" : "VRCForge: Set GameObject Active";
                Undo.SetCurrentGroupName(groupName);
                Undo.RecordObject(target, $"Set Active {target.name}");
                target.SetActive(active);
                mutationStarted = true;
                EditorUtility.SetDirty(target);
                Undo.FlushUndoRecordObjects();
                EditorSceneManager.MarkSceneDirty(targetScene);
                Undo.CollapseUndoOperations(undoGroup);

                var afterScene = SceneObjectCopyCore.ResolveLoadedSceneSnapshot(beforeScene.Scene, "target scene");
                var readback = ComponentCrudCore.ResolveLiveGameObject(target.GetInstanceID(), afterScene);
                if (!ReferenceEquals(readback, target)
                    || readback.activeSelf != active
                    || afterScene.Guid != beforeScene.Guid
                    || afterScene.Handle != beforeScene.Handle)
                {
                    throw new InvalidOperationException("The active state in-memory readback was not exact.");
                }

                var journalEntryId = SceneMutationJournal.RecordGameObjectActive(
                    ToolName,
                    groupName,
                    afterScene.Scene,
                    readback,
                    oldActive,
                    readback.activeSelf);

                var payload = new
                {
                    action = "set_gameobject_active",
                    preview = false,
                    editModePreview = isEditModePreview,
                    gameObjectPath = goPath,
                    oldActive,
                    newActive = readback.activeSelf,
                    activeInHierarchy = readback.activeInHierarchy,
                    scenePath = afterScene.Path,
                    sceneGuid = afterScene.Guid,
                    sceneHandle = afterScene.Handle,
                    sceneMutationJournalId = journalEntryId,
                    coreInstanceId = SceneMutationJournal.EffectiveInstanceId,
                    sceneSaved = false,
                    saved = false,
                    sceneDirty = afterScene.Scene.isDirty,
                    inMemoryReadback = true,
                    readbackVerified = true,
                    persistedReadback = false,
                    verified = true,
                    committed = true,
                    commitState = "committed",
                    persistenceState = "in_memory",
                    readbackState = "verified",
                    sceneSaveNotice = SceneObjectCopyCore.SceneNotSavedNotice,
                    note = SceneObjectCopyCore.SceneNotSavedNotice,
                    readback = new { persisted = false, inMemory = true, gameObjectPath = goPath, active = readback.activeSelf }
                };
                return VRCForgeToolResult.Completed($"Set '{goPath}' active-self to {readback.activeSelf}（{SceneObjectCopyCore.SceneNotSavedNotice}）.", payload);
            }
            catch (ComponentCrudCore.GameObjectAmbiguousException ex)
            {
                return ComponentCrudCore.TargetLookupFailureResult(ex, true, "set_gameobject_active", p.gameObjectPath, p.scenePath, p.globalObjectId);
            }
            catch (ComponentCrudCore.GameObjectNotFoundException ex)
            {
                return ComponentCrudCore.TargetLookupFailureResult(ex, true, "set_gameobject_active", p.gameObjectPath, p.scenePath, p.globalObjectId);
            }
            catch (Exception ex)
            {
                var restored = !mutationStarted;
                try
                {
                    if (mutationStarted && target != null && beforeScene != null && undoGroup >= 0)
                    {
                        Undo.FlushUndoRecordObjects();
                        Undo.RevertAllDownToGroup(undoGroup);
                        var cleanup = SceneObjectCopyCore.ResolveLoadedSceneSnapshot(
                            beforeScene.Scene,
                            "restored target scene");
                        restored = cleanup.Guid == beforeScene.Guid
                            && cleanup.Handle == beforeScene.Handle
                            && target.activeSelf == originalActive;
                    }
                }
                catch
                {
                    restored = false;
                }
                return VRCForgeToolResult.FailedWithException($"Set GameObject active failed: {ex.Message}",
                    ex,
                    new
                    {
                        mutationStarted,
                        restored,
                        cleanupVerified = restored,
                        cleanupRequired = !restored,
                        checkpointRecoveryRequired = !restored,
                        operationState = restored ? "restored" : "checkpoint_restore_required"
                    });
            }
        }

        private static object HandleBatchCommand(JObject rawParams)
        {
            var p = rawParams.ToObject<SetGameObjectActiveParameters>() ?? new SetGameObjectActiveParameters();
            var mutationStarted = false;
            var undoGroup = -1;
            SavedSceneSnapshot beforeScene = null;
            var resolved = new List<BatchActiveTarget>();
            var currentPath = string.Empty;
            var currentScenePath = p.scenePath ?? string.Empty;
            var currentGlobalId = string.Empty;
            try
            {
                if (rawParams["gameObjectPath"] != null || rawParams["objectPath"] != null
                    || rawParams["globalObjectId"] != null || rawParams["active"] != null || rawParams["isActive"] != null)
                {
                    return VRCForgeToolResult.Failed("Batch 'items' cannot be combined with top-level gameObjectPath, objectPath, globalObjectId, or active.");
                }
                if (!(rawParams["items"] is JArray itemsArray) || itemsArray.Count == 0 || itemsArray.Count > 64)
                {
                    return VRCForgeToolResult.Failed("Batch 'items' must be a non-empty array with at most 64 entries.");
                }
                if (rawParams["editModePreview"] != null && rawParams["editModePreview"].Type != JTokenType.Boolean)
                {
                    return VRCForgeToolResult.Failed("editModePreview must be a boolean.");
                }
                var isEditModePreview = rawParams["editModePreview"]?.Value<bool>() ?? false;

                var seenIds = new HashSet<int>();
                var targetScene = default(Scene);
                for (var index = 0; index < itemsArray.Count; index++)
                {
                    if (!(itemsArray[index] is JObject itemObj))
                    {
                        return VRCForgeToolResult.Failed($"Batch item at index {index} must be an object.");
                    }
                    foreach (var prop in itemObj.Properties())
                    {
                        if (prop.Name != "gameObjectPath" && prop.Name != "objectPath"
                            && prop.Name != "scenePath" && prop.Name != "globalObjectId" && prop.Name != "active")
                        {
                            return VRCForgeToolResult.Failed($"Unsupported field '{prop.Name}' in batch item at index {index}.");
                        }
                    }
                    if (itemObj["active"] == null || itemObj["active"].Type != JTokenType.Boolean)
                    {
                        return VRCForgeToolResult.Failed($"Batch item at index {index} requires an explicit boolean 'active'.");
                    }
                    currentPath = (itemObj["gameObjectPath"] ?? itemObj["objectPath"])?.ToString() ?? string.Empty;
                    currentScenePath = itemObj["scenePath"]?.ToString() ?? p.scenePath ?? string.Empty;
                    currentGlobalId = itemObj["globalObjectId"]?.ToString() ?? string.Empty;
                    if (string.IsNullOrWhiteSpace(currentPath) && string.IsNullOrWhiteSpace(currentGlobalId))
                    {
                        return VRCForgeToolResult.Failed($"Batch item at index {index} requires gameObjectPath or globalObjectId.");
                    }
                    var itemTarget = ComponentCrudCore.ResolveGameObject(currentPath, currentScenePath, currentGlobalId);
                    var goPath = ComponentCrudCore.GetHierarchyPath(itemTarget.transform);
                    if (!seenIds.Add(itemTarget.GetInstanceID()))
                    {
                        return VRCForgeToolResult.Failed($"Duplicate target GameObject in batch 'items': '{goPath}'.");
                    }
                    if (!targetScene.IsValid())
                    {
                        targetScene = itemTarget.scene;
                    }
                    else if (itemTarget.scene != targetScene)
                    {
                        return VRCForgeToolResult.Failed("All batch 'items' targets must belong to the same loaded scene.");
                    }
                    resolved.Add(new BatchActiveTarget
                    {
                        Target = itemTarget,
                        GameObjectPath = goPath,
                        GlobalObjectId = GlobalObjectId.GetGlobalObjectIdSlow(itemTarget).ToString(),
                        OriginalActive = itemTarget.activeSelf,
                        RequestedActive = itemObj["active"].ToObject<bool>()
                    });
                }

                var previewItems = resolved.Select(entry => new
                {
                    gameObjectPath = entry.GameObjectPath,
                    objectPath = entry.GameObjectPath,
                    globalObjectId = entry.GlobalObjectId,
                    oldActive = entry.OriginalActive,
                    newActive = entry.RequestedActive,
                    active = entry.RequestedActive,
                    changed = entry.OriginalActive != entry.RequestedActive
                }).ToArray();
                var restoreItems = resolved.Select(entry => new
                {
                    gameObjectPath = entry.GameObjectPath,
                    objectPath = entry.GameObjectPath,
                    active = entry.OriginalActive
                }).ToArray();

                if (p.preview ?? false)
                {
                    return VRCForgeToolResult.Completed(
                        $"Preview: would set {resolved.Count} scene GameObjects in one Undo group.",
                        new
                        {
                            action = "set_gameobject_active",
                            batch = true,
                            preview = true,
                            editModePreview = isEditModePreview,
                            itemCount = resolved.Count,
                            changedCount = resolved.Count(entry => entry.OriginalActive != entry.RequestedActive),
                            items = previewItems,
                            restoreItems
                        });
                }

                var blocked = SceneWritePreflight.CheckEditMode();
                if (blocked != null) return blocked;
                beforeScene = SceneObjectCopyCore.ResolveLoadedSceneSnapshot(targetScene, "target scene");
                var groupName = isEditModePreview
                    ? "VRCForge: Batch Edit-Mode Visibility Preview"
                    : "VRCForge: Set GameObject Active Batch";

                Undo.IncrementCurrentGroup();
                undoGroup = Undo.GetCurrentGroup();
                Undo.SetCurrentGroupName(groupName);
                Undo.RecordObjects(resolved.Select(entry => (UnityEngine.Object)entry.Target).ToArray(), groupName);
                foreach (var entry in resolved)
                {
                    entry.Target.SetActive(entry.RequestedActive);
                    mutationStarted = true;
                    EditorUtility.SetDirty(entry.Target);
                }
                Undo.FlushUndoRecordObjects();
                EditorSceneManager.MarkSceneDirty(targetScene);
                Undo.CollapseUndoOperations(undoGroup);

                var afterScene = SceneObjectCopyCore.ResolveLoadedSceneSnapshot(beforeScene.Scene, "target scene");
                if (afterScene.Guid != beforeScene.Guid || afterScene.Handle != beforeScene.Handle)
                {
                    throw new InvalidOperationException("The target scene identity changed during batch visibility update.");
                }

                var journalChanges = new List<SceneMutationJournal.GameObjectActiveChange>(resolved.Count);
                var resultItems = new List<object>(resolved.Count);
                foreach (var entry in resolved)
                {
                    var readback = ComponentCrudCore.ResolveLiveGameObject(entry.Target.GetInstanceID(), afterScene);
                    if (!ReferenceEquals(readback, entry.Target) || readback.activeSelf != entry.RequestedActive)
                    {
                        throw new InvalidOperationException($"The active state in-memory readback was not exact for '{entry.GameObjectPath}'.");
                    }
                    journalChanges.Add(new SceneMutationJournal.GameObjectActiveChange
                    {
                        Target = readback,
                        BeforeActive = entry.OriginalActive,
                        AgentWrittenActive = readback.activeSelf
                    });
                    resultItems.Add(new
                    {
                        gameObjectPath = entry.GameObjectPath,
                        objectPath = entry.GameObjectPath,
                        globalObjectId = entry.GlobalObjectId,
                        oldActive = entry.OriginalActive,
                        newActive = readback.activeSelf,
                        active = readback.activeSelf,
                        activeInHierarchy = readback.activeInHierarchy,
                        changed = entry.OriginalActive != readback.activeSelf
                    });
                }

                var journalEntryId = SceneMutationJournal.RecordGameObjectActiveBatch(
                    ToolName,
                    groupName,
                    afterScene.Scene,
                    journalChanges);
                var changedCount = resolved.Count(entry => entry.OriginalActive != entry.RequestedActive);
                var payload = new
                {
                    action = "set_gameobject_active",
                    batch = true,
                    preview = false,
                    editModePreview = isEditModePreview,
                    undoGroup,
                    undoGroupName = groupName,
                    singleUndoRestoreSupported = true,
                    itemCount = resolved.Count,
                    changedCount,
                    items = resultItems.ToArray(),
                    restoreItems,
                    scenePath = afterScene.Path,
                    sceneGuid = afterScene.Guid,
                    sceneHandle = afterScene.Handle,
                    sceneMutationJournalId = journalEntryId,
                    coreInstanceId = SceneMutationJournal.EffectiveInstanceId,
                    sceneSaved = false,
                    saved = false,
                    sceneDirty = afterScene.Scene.isDirty,
                    inMemoryReadback = true,
                    readbackVerified = true,
                    persistedReadback = false,
                    verified = true,
                    committed = true,
                    commitState = "committed",
                    persistenceState = "in_memory",
                    readbackState = "verified",
                    sceneSaveNotice = SceneObjectCopyCore.SceneNotSavedNotice,
                    note = SceneObjectCopyCore.SceneNotSavedNotice,
                    readback = new
                    {
                        persisted = false,
                        inMemory = true,
                        verified = true,
                        batch = true,
                        items = resultItems.ToArray()
                    }
                };
                return VRCForgeToolResult.Completed(
                    $"Updated {resolved.Count} GameObjects in one Undo group ({changedCount} changed; {SceneObjectCopyCore.SceneNotSavedNotice}).",
                    payload);
            }
            catch (ComponentCrudCore.GameObjectAmbiguousException ex)
            {
                return ComponentCrudCore.TargetLookupFailureResult(ex, true, "set_gameobject_active", currentPath, currentScenePath, currentGlobalId);
            }
            catch (ComponentCrudCore.GameObjectNotFoundException ex)
            {
                return ComponentCrudCore.TargetLookupFailureResult(ex, true, "set_gameobject_active", currentPath, currentScenePath, currentGlobalId);
            }
            catch (Exception ex)
            {
                var restored = !mutationStarted;
                try
                {
                    if (mutationStarted && beforeScene != null && undoGroup >= 0)
                    {
                        Undo.FlushUndoRecordObjects();
                        Undo.RevertAllDownToGroup(undoGroup);
                        var cleanup = SceneObjectCopyCore.ResolveLoadedSceneSnapshot(
                            beforeScene.Scene,
                            "restored target scene");
                        restored = cleanup.Guid == beforeScene.Guid
                            && cleanup.Handle == beforeScene.Handle
                            && resolved.All(entry => entry.Target != null && entry.Target.activeSelf == entry.OriginalActive);
                    }
                }
                catch
                {
                    restored = false;
                }
                return VRCForgeToolResult.FailedWithException($"Batch set GameObject active failed: {ex.Message}",
                    ex,
                    new
                    {
                        mutationStarted,
                        restored,
                        cleanupVerified = restored,
                        cleanupRequired = !restored,
                        checkpointRecoveryRequired = !restored,
                        operationState = restored ? "restored" : "checkpoint_restore_required"
                    });
            }
        }
    }
}
