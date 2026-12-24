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
    [VRCForgeCommand(
        toolId: "vrc_set_static_editor_flags",
        Access = VRCForgeCommandAccess.RequiresApproval,
        PreviewMode = VRCForgePreviewMode.Explicit,
        Summary = "when-to-use: through approval, preview or change Unity static editor flags on one exact scene GameObject and optionally all descendants through Undo. when-NOT-to-use: do not save the scene or change import settings. Negative example: do not use a prefab asset path where a loaded scene object path is required."
    )]
    public static class SetStaticEditorFlagsTool
    {
        private const string ResultSchema = "vrcforge.static_editor_flags.v1";

        public sealed class Parameters
        {
            [VRCForgeInput("Exact loaded scene GameObject hierarchy path.", IsRequired = true)] public string gameObjectPath { get; set; } = "";
            [VRCForgeInput("Optional exact loaded scene asset path.", IsRequired = false)] public string scenePath { get; set; } = "";
            [VRCForgeInput("StaticEditorFlags names. An empty list clears all flags.", IsRequired = true)] public string[] flags { get; set; } = Array.Empty<string>();
            [VRCForgeInput("Apply the flags to all descendants, including inactive objects.", IsRequired = false)] public bool? includeChildren { get; set; } = false;
            [VRCForgeInput("Return a non-mutating preview.", IsRequired = false)] public bool? preview { get; set; } = false;
        }

        public static object HandleCommand(JObject args)
        {
            var undoGroup = -1;
            var mutationStarted = false;
            var originalFlags = new Dictionary<GameObject, StaticEditorFlags>();
            try
            {
                var p = (args ?? new JObject()).ToObject<Parameters>() ?? new Parameters();
                var target = ComponentCrudCore.ResolveGameObject(p.gameObjectPath, p.scenePath, "");
                var requested = p.flags ?? Array.Empty<string>();
                var targetFlags = ParseFlags(requested);
                var includeChildren = p.includeChildren ?? false;
                var objects = includeChildren
                    ? target.GetComponentsInChildren<Transform>(true).Select(transform => transform.gameObject).ToArray()
                    : new[] { target };
                var before = objects.Select(gameObject => new FlagState(
                    ComponentCrudCore.GetHierarchyPath(gameObject.transform), GameObjectUtility.GetStaticEditorFlags(gameObject))).ToArray();
                foreach (var gameObject in objects) originalFlags[gameObject] = GameObjectUtility.GetStaticEditorFlags(gameObject);
                var changed = before.Any(state => state.Flags != targetFlags);
                var scene = target.scene;

                if (p.preview ?? false)
                {
                    return VRCForgeToolResult.Completed("Static editor flags preview completed without mutation.", new
                    {
                        schema = ResultSchema, ok = true, preview = true,
                        gameObjectPath = ComponentCrudCore.GetHierarchyPath(target.transform),
                        scenePath = scene.path, includeChildren, flags = requested,
                        beforeFlags = before.Select(state => new { gameObjectPath = state.Path, flags = FlagNames(state.Flags) }).ToArray(),
                        targetFlags = FlagNames(targetFlags), wouldChange = changed
                    });
                }

                if (changed)
                {
                    var blocked = SceneWritePreflight.CheckEditMode();
                    if (blocked != null) return blocked;
                    if (!scene.IsValid() || !scene.isLoaded) throw new InvalidOperationException("The target scene is not loaded.");
                    Undo.IncrementCurrentGroup();
                    undoGroup = Undo.GetCurrentGroup();
                    Undo.SetCurrentGroupName("VRCForge: Set Static Editor Flags");
                    foreach (var gameObject in objects)
                    {
                        Undo.RecordObject(gameObject, "Set Static Editor Flags");
                        GameObjectUtility.SetStaticEditorFlags(gameObject, targetFlags);
                        if (PrefabUtility.IsPartOfPrefabInstance(gameObject))
                            PrefabUtility.RecordPrefabInstancePropertyModifications(gameObject);
                        EditorUtility.SetDirty(gameObject);
                        mutationStarted = true;
                    }
                    Undo.FlushUndoRecordObjects();
                    EditorSceneManager.MarkSceneDirty(scene);
                    Undo.CollapseUndoOperations(undoGroup);
                }

                var readback = objects.Select(gameObject => new FlagState(
                    ComponentCrudCore.GetHierarchyPath(gameObject.transform), GameObjectUtility.GetStaticEditorFlags(gameObject))).ToArray();
                if (readback.Any(state => state.Flags != targetFlags))
                    throw new InvalidOperationException("Unity did not read back the requested static flags for every selected GameObject.");
                return VRCForgeToolResult.Completed("Static editor flags were read back from the selected scene GameObjects.", new
                {
                    schema = ResultSchema, ok = true, executed = true, changed, verified = true,
                    gameObjectPath = ComponentCrudCore.GetHierarchyPath(target.transform), scenePath = scene.path,
                    includeChildren, flags = requested,
                    readback = readback.Select(state => new { gameObjectPath = state.Path, flags = FlagNames(state.Flags) }).ToArray()
                });
            }
            catch (Exception exception)
            {
                var restored = !mutationStarted;
                if (undoGroup >= 0)
                {
                    try
                    {
                        Undo.FlushUndoRecordObjects();
                        Undo.RevertAllDownToGroup(undoGroup);
                        restored = originalFlags.All(pair => GameObjectUtility.GetStaticEditorFlags(pair.Key) == pair.Value);
                    }
                    catch { restored = false; }
                }
                if (mutationStarted)
                    return VRCForgeToolResult.Failed("Setting static editor flags failed after mutation started. " + exception.Message,
                        new { schema = ResultSchema, ok = false, executed = true, changed = true, verified = false,
                              mutationStarted = true, restored, cleanupVerified = restored, cleanupRequired = !restored,
                              checkpointRestoreRequired = !restored, error = exception.Message });
                return VRCForgeToolResult.RejectedBeforeMutation("static_editor_flags_rejected", exception.Message,
                    "unity_core_tool", "pre_mutation_validation", false, new { schema = ResultSchema, ok = false }, exception: exception);
            }
        }

        private static StaticEditorFlags ParseFlags(IEnumerable<string> names)
        {
            var result = (StaticEditorFlags)0;
            foreach (var name in names)
            {
                if (string.IsNullOrEmpty(name) || !Enum.IsDefined(typeof(StaticEditorFlags), name))
                    throw new InvalidOperationException("Unknown StaticEditorFlags name: " + (name ?? "<null>"));
                result |= (StaticEditorFlags)Enum.Parse(typeof(StaticEditorFlags), name);
            }
            return result;
        }

        private static string[] FlagNames(StaticEditorFlags flags)
        {
            return Enum.GetNames(typeof(StaticEditorFlags))
                .Where(name => name != "None")
                .Where(name => {
                    var flag = (StaticEditorFlags)Enum.Parse(typeof(StaticEditorFlags), name);
                    return flag != 0 && (flags & flag) == flag;
                })
                .Distinct(StringComparer.Ordinal)
                .ToArray();
        }

        private readonly struct FlagState
        {
            internal readonly string Path;
            internal readonly StaticEditorFlags Flags;
            internal FlagState(string path, StaticEditorFlags flags) { Path = path; Flags = flags; }
        }
    }
}
