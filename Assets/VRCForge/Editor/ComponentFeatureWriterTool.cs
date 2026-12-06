using System;
using System.Collections.Generic;
using System.Globalization;
using System.Linq;
using VRCForge.Core.MCP;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;

namespace VRCForge.Editor
{
    [VRCForgeCommand(
        toolId: "vrc_create_component_feature",
        PreviewMode = VRCForgePreviewMode.Explicit,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "When to use: preview or CreateNew one VRCFury Toggle or Armature Link through the installed public API and supervised scene-write lane. When NOT to use: do not use for Modular Avatar, arbitrary components, or editing existing VRCFury features. Negative example: do not use it to add a Modular Avatar Menu Installer."
    )]
    public static class ComponentFeatureWriterTool
    {
        public enum FeatureKind { toggle, armature_link }

        public class Parameters
        {
            [VRCForgeInput("Saved scene asset path.", IsRequired = true)] public string scenePath { get; set; } = "";
            [VRCForgeInput("Scene object hierarchy path that receives the feature.", IsRequired = true)] public string gameObjectPath { get; set; } = "";
            [VRCForgeInput("Feature kind.", IsRequired = true)] public FeatureKind featureKind { get; set; }
            [VRCForgeInput("Return the verified plan without mutation.", IsRequired = true)] public bool preview { get; set; }
            [VRCForgeInput("Must be false for preview and true for apply.", IsRequired = true)] public bool saveScene { get; set; }
            [VRCForgeInput("Menu path; required only for toggle.", IsRequired = false)] public string menuPath { get; set; } = "";
            [VRCForgeInput("One to 32 target object paths; required only for toggle.", IsRequired = false)] public string[] targetObjectPaths { get; set; } = new string[0];
            [VRCForgeInput("Use a slider control; required only for toggle.", IsRequired = false)] public bool? slider { get; set; }
            [VRCForgeInput("Default toggle state; required only for toggle.", IsRequired = false)] public bool? defaultOn { get; set; }
            [VRCForgeInput("Persist the toggle parameter; required only for toggle.", IsRequired = false)] public bool? saved { get; set; }
            [VRCForgeInput("Optional global parameter; valid only for toggle.", IsRequired = false)] public string globalParameter { get; set; } = "";
            [VRCForgeInput("Source armature path; required only for armature_link.", IsRequired = false)] public string linkFromPath { get; set; } = "";
            [VRCForgeInput("Target objects with targetKind, target, and optional offset; required only for armature_link.", IsRequired = false)] public JArray linkTargets { get; set; } = new JArray();
            [VRCForgeInput("Link recursively; required only for armature_link.", IsRequired = false)] public bool? recursive { get; set; }
            [VRCForgeInput("Align linked transforms; required only for armature_link.", IsRequired = false)] public bool? align { get; set; }
            [VRCForgeInput("Verified project path from preview; optional target check for apply.", IsRequired = false)] public string expectedProjectPath { get; set; } = "";
            [VRCForgeInput("Verified scene GUID from preview; optional target check for apply.", IsRequired = false)] public string expectedSceneGuid { get; set; } = "";
            [VRCForgeInput("Verified scene handle from preview; optional target check for apply.", IsRequired = false)] public int? expectedSceneHandle { get; set; }
            [VRCForgeInput("Scene disk version captured by preview.", IsRequired = false)] public string expectedSceneFileVersion { get; set; }
            [VRCForgeInput("Verified host object identity from preview; optional target check for apply.", IsRequired = false)] public string expectedHostObjectId { get; set; } = "";
            [VRCForgeInput("Verified component type from preview; optional target check for apply.", IsRequired = false)] public string expectedComponentType { get; set; } = "";
            [VRCForgeInput("Verified component index from preview; optional target check for apply.", IsRequired = false)] public int? expectedComponentIndex { get; set; }
        }

        public const string ToolName = "vrc_create_component_feature";

        private static readonly HashSet<string> CommonRequestKeys = new HashSet<string>(
            new[] { "scenePath", "gameObjectPath", "featureKind", "preview" },
            StringComparer.Ordinal);

        private static readonly HashSet<string> ToggleRequestKeys = new HashSet<string>(
            new[] { "menuPath", "targetObjectPaths", "slider", "defaultOn", "saved", "globalParameter" },
            StringComparer.Ordinal);

        private static readonly HashSet<string> ArmatureRequestKeys = new HashSet<string>(
            new[] { "linkFromPath", "linkTargets", "recursive", "align" },
            StringComparer.Ordinal);

        private static readonly HashSet<string> ExpectedKeys = new HashSet<string>(
            new[]
            {
                "expectedProjectPath",
                "expectedSceneGuid",
                "expectedSceneHandle",
                "expectedHostObjectId",
                "expectedComponentType",
                "expectedComponentIndex"
            },
            StringComparer.Ordinal);

        public static object HandleCommand(JObject @params)
        {
            try
            {
                var parameters = @params ?? throw new ComponentFeatureWriteException(
                    "Component feature arguments are required.");
                var preview = ReadStrictBoolean(parameters, "preview");
                var saveScene = parameters["saveScene"] == null ? false : ReadStrictBoolean(parameters, "saveScene");
                var request = ParseRequest(parameters, preview);
                if (preview && saveScene)
                {
                    throw new ComponentFeatureWriteException("Component feature preview cannot save a scene.");
                }

                var snapshot = ComponentFeatureWriteCore.BuildPreview(request, preview ? null : parameters);
                if (preview)
                {
                    return ComponentFeatureWriteCore.Success(
                        snapshot.ToPayload(snapshot.Scene));
                }

                ValidateExpected(parameters, snapshot);
                return Apply(snapshot);
            }
            catch (Exception exception)
            {
                return ComponentFeatureWriteCore.Failure(exception);
            }
        }

        private static object Apply(ComponentFeaturePreviewSnapshot snapshot)
        {
            Undo.IncrementCurrentGroup();
            var undoGroup = Undo.GetCurrentGroup();
            Undo.SetCurrentGroupName("VRCForge: Create Component Feature");
            Component created = null;
            var mutationStarted = false;
            try
            {
                mutationStarted = true;
                Undo.RegisterCompleteObjectUndo(
                    snapshot.Host.Host,
                    "VRCForge: Create Component Feature");
                ComponentFeatureWriteCore.InvokePublicCreate(snapshot, out created);
                if (created == null)
                {
                    throw new ComponentFeatureWriteException("The component feature component was not created.");
                }
                Undo.RegisterCreatedObjectUndo(created, "VRCForge: Create Component Feature");
                EditorSceneManager.MarkSceneDirty(snapshot.Scene.Scene);
                var after = ComponentFeatureWriteCore.ResolveSavedScene(snapshot.Request.ScenePath, priorScene: snapshot.Scene);
                if (after.Guid != snapshot.Scene.Guid
                    || after.Handle != snapshot.Scene.Handle)
                {
                    throw new ComponentFeatureWriteException("The component feature scene evidence is invalid.");
                }
                var components = ComponentFeatureWriteCore.GetRootComponents(
                    snapshot.Host.Host,
                    snapshot.Compatibility.RootComponentType);
                if (components.Count != snapshot.Host.ComponentIndex + 1
                    || !ReferenceEquals(components[snapshot.Host.ComponentIndex], created))
                {
                    throw new ComponentFeatureWriteException("The component feature in-memory component identity changed.");
                }
                var inMemoryReadback = ComponentFeatureWriteCore.ReadExactFeature(
                    created,
                    snapshot.Request.FeatureKind);
                ComponentFeatureWriteCore.VerifyReadback(snapshot, created, inMemoryReadback);
                Undo.CollapseUndoOperations(undoGroup);
                var journalEntryId = SceneMutationJournal.RecordCreatedComponent(
                    ToolName,
                    "Create Component Feature",
                    after.Scene,
                    snapshot.Host.Host,
                    created);
                var applyPayload = ComponentFeatureWriteCore.BuildApplyPayload(
                    snapshot,
                    created,
                    inMemoryReadback,
                    after);
                applyPayload["sceneMutationJournalId"] = journalEntryId;
                applyPayload["coreInstanceId"] = SceneMutationJournal.EffectiveInstanceId;
                return ComponentFeatureWriteCore.Success(applyPayload);
            }
            catch (Exception exception)
            {
                if (!mutationStarted)
                {
                    throw;
                }
                var restored = TryRestoreFailedApply(snapshot, created, undoGroup);
                return ComponentFeatureWriteCore.BuildMutationFailure(restored, exception);
            }
        }

        private static bool TryRestoreFailedApply(
            ComponentFeaturePreviewSnapshot snapshot,
            Component created,
            int undoGroup)
        {
            try
            {
                if (created != null)
                {
                    UnityEngine.Object.DestroyImmediate(created);
                }
                else
                {
                    var candidates = ComponentFeatureWriteCore.GetRootComponents(
                        snapshot.Host.Host,
                        snapshot.Compatibility.RootComponentType);
                    var expectedType = snapshot.Request.FeatureKind == ComponentFeatureWriteCore.ToggleKind
                        ? ComponentFeatureWriteCore.ToggleSerializedType
                        : ComponentFeatureWriteCore.ArmatureSerializedType;
                    var createdCandidates = candidates
                        .Skip(snapshot.Host.ComponentIndex)
                        .Where(component => ComponentFeatureWriteCore.ReadManagedReferenceType(component) == expectedType)
                        .ToList();
                    if (createdCandidates.Count == 1)
                    {
                        UnityEngine.Object.DestroyImmediate(createdCandidates[0]);
                    }
                }
                Undo.RevertAllDownToGroup(undoGroup);
                var after = ComponentFeatureWriteCore.ResolveSavedScene(snapshot.Request.ScenePath, priorScene: snapshot.Scene);
                var roots = ComponentFeatureWriteCore.GetRootComponents(
                    snapshot.Host.Host,
                    snapshot.Compatibility.RootComponentType);
                return roots.Count == snapshot.Host.ComponentIndex
                    && after.Guid == snapshot.Scene.Guid
                    && after.Handle == snapshot.Scene.Handle
                    && after.MetaDigest == snapshot.Scene.MetaDigest
                    && after.MetaIdentity == snapshot.Scene.MetaIdentity;
            }
            catch
            {
                return false;
            }
        }

        private static ComponentFeatureRequest ParseRequest(JObject parameters, bool preview)
        {
            var featureKind = ReadRequiredText(parameters, "featureKind", 128);
            if (featureKind != ComponentFeatureWriteCore.ToggleKind
                && featureKind != ComponentFeatureWriteCore.ArmatureLinkKind)
            {
                throw new ComponentFeatureWriteException("featureKind is unsupported.");
            }
            var featureKeys = featureKind == ComponentFeatureWriteCore.ToggleKind
                ? ToggleRequestKeys
                : ArmatureRequestKeys;
            var allowed = new HashSet<string>(CommonRequestKeys, StringComparer.Ordinal);
            allowed.UnionWith(featureKeys);
            allowed.Add("saveScene");
            if (preview)
            {
                allowed.Add("expectedProjectPath");
            }
            else
            {
                allowed.UnionWith(ExpectedKeys);
                allowed.Add("expectedSceneFileVersion");
            }
            if (parameters.Properties().Any(property => !allowed.Contains(property.Name)))
            {
                throw new ComponentFeatureWriteException(
                    "Component feature arguments contain unsupported fields.");
            }
            if (CommonRequestKeys.Concat(featureKeys)
                .Any(key => parameters.Property(key, StringComparison.Ordinal) == null))
            {
                throw new ComponentFeatureWriteException("Component feature arguments are incomplete.");
            }

            var request = new ComponentFeatureRequest
            {
                ScenePath = NormalizeScenePath(ReadOptionalText(parameters, "scenePath", 2048)),
                GameObjectPath = NormalizeHierarchyPath(
                    ReadRequiredText(parameters, "gameObjectPath", 2048),
                    "gameObjectPath"),
                FeatureKind = featureKind
            };
            if (featureKind == ComponentFeatureWriteCore.ToggleKind)
            {
                request.MenuPath = NormalizeHierarchyPath(
                    ReadRequiredText(parameters, "menuPath", 2048),
                    "menuPath");
                request.TargetObjectPaths = ReadUniquePathArray(
                    parameters,
                    "targetObjectPaths",
                    1,
                    32);
                request.Slider = ReadStrictBoolean(parameters, "slider");
                request.DefaultOn = ReadStrictBoolean(parameters, "defaultOn");
                request.Saved = ReadStrictBoolean(parameters, "saved");
                request.GlobalParameter = ReadOptionalText(parameters, "globalParameter", 128);
                if (request.GlobalParameter.Any(character =>
                    !((character >= 'A' && character <= 'Z')
                        || (character >= 'a' && character <= 'z')
                        || (character >= '0' && character <= '9')
                        || character == '_'
                        || character == '.'
                        || character == '-')))
                {
                    throw new ComponentFeatureWriteException("globalParameter is invalid.");
                }
                return request;
            }

            request.LinkFromPath = NormalizeHierarchyPath(
                ReadRequiredText(parameters, "linkFromPath", 2048),
                "linkFromPath");
            request.Recursive = ReadStrictBoolean(parameters, "recursive");
            request.Align = ReadStrictBoolean(parameters, "align");
            var links = parameters["linkTargets"] as JArray
                ?? throw new ComponentFeatureWriteException("linkTargets must be an array.");
            if (links.Count < 1)
            {
                throw new ComponentFeatureWriteException("linkTargets must contain a target.");
            }
            var seen = new HashSet<string>(StringComparer.Ordinal);
            foreach (var token in links)
            {
                var item = token as JObject
                    ?? throw new ComponentFeatureWriteException(
                        "Each armature target must match its fixed schema.");
                if (!new HashSet<string>(
                    item.Properties().Select(property => property.Name),
                    StringComparer.Ordinal).SetEquals(new[] { "targetKind", "target", "offset" }))
                {
                    throw new ComponentFeatureWriteException(
                        "Each armature target must match its fixed schema.");
                }
                var targetKind = ReadRequiredText(item, "targetKind", 128);
                if (targetKind != "humanoid_bone"
                    && targetKind != "game_object"
                    && targetKind != "relative_path")
                {
                    throw new ComponentFeatureWriteException("Armature target kind is unsupported.");
                }
                var target = ReadRequiredText(item, "target", 2048);
                if (targetKind != "humanoid_bone")
                {
                    target = NormalizeHierarchyPath(target, "target");
                }
                else if (!Enum.TryParse(target, false, out HumanBodyBones bone)
                    || bone == HumanBodyBones.LastBone)
                {
                    throw new ComponentFeatureWriteException("The humanoid bone target is unsupported.");
                }
                var offset = ReadOptionalText(item, "offset", 512);
                if (!string.IsNullOrEmpty(offset))
                {
                    offset = NormalizeHierarchyPath(offset, "offset");
                }
                if (targetKind == "relative_path" && !string.IsNullOrEmpty(offset))
                {
                    throw new ComponentFeatureWriteException(
                        "relative_path targets cannot include a second offset.");
                }
                var key = targetKind + "\u001f" + target + "\u001f" + offset;
                if (!seen.Add(key))
                {
                    throw new ComponentFeatureWriteException(
                        "Duplicate armature targets are not supported.");
                }
                request.LinkTargets.Add(new ComponentFeatureLinkRequest
                {
                    TargetKind = targetKind,
                    Target = target,
                    Offset = offset
                });
            }
            return request;
        }

        private static void ValidateExpected(
            JObject parameters,
            ComponentFeaturePreviewSnapshot snapshot)
        {
            var expectedProjectPath = (parameters["expectedProjectPath"]?.ToString() ?? string.Empty).Trim();
            if (!string.IsNullOrEmpty(expectedProjectPath)
                && !ComponentFeatureWriteCore.ProjectPathMatches(expectedProjectPath))
            {
                throw new VRCForgeTargetChangedException("Component feature target project changed before execution.");
            }
            var expectedSceneGuid = (parameters["expectedSceneGuid"]?.ToString() ?? string.Empty).Trim();
            if (!string.IsNullOrEmpty(expectedSceneGuid)
                && !string.Equals(expectedSceneGuid, snapshot.Scene.Guid, StringComparison.OrdinalIgnoreCase))
            {
                throw new VRCForgeTargetChangedException("Component feature target scene GUID changed before execution.");
            }
            var handleToken = parameters["expectedSceneHandle"];
            if (handleToken != null && handleToken.Type != JTokenType.Null
                && ReadStrictInteger(parameters, "expectedSceneHandle") != snapshot.Scene.Handle)
            {
                throw new VRCForgeTargetChangedException("Component feature target scene handle changed before execution.");
            }
            var expectedHostObjectId = (parameters["expectedHostObjectId"]?.ToString() ?? string.Empty).Trim();
            if (!string.IsNullOrEmpty(expectedHostObjectId)
                && !string.Equals(expectedHostObjectId, snapshot.Host.ObjectId, StringComparison.Ordinal))
            {
                throw new VRCForgeTargetChangedException("Component feature target host changed before execution.");
            }
            var expectedComponentType = (parameters["expectedComponentType"]?.ToString() ?? string.Empty).Trim();
            if (!string.IsNullOrEmpty(expectedComponentType)
                && !string.Equals(expectedComponentType, snapshot.Host.ComponentType, StringComparison.Ordinal))
            {
                throw new VRCForgeTargetChangedException("Component feature target type changed before execution.");
            }
            var indexToken = parameters["expectedComponentIndex"];
            if (indexToken != null && indexToken.Type != JTokenType.Null
                && ReadStrictInteger(parameters, "expectedComponentIndex") != snapshot.Host.ComponentIndex)
            {
                throw new VRCForgeTargetChangedException("Component feature component index changed before execution.");
            }
        }

        private static string ReadRequiredText(JObject source, string key, int maximum)
        {
            var token = source[key];
            if (token == null || token.Type != JTokenType.String)
            {
                throw new ComponentFeatureWriteException(key + " must be text.");
            }
            var value = token.Value<string>()?.Trim() ?? string.Empty;
            if (value.Length == 0
                || value.Length > maximum
                || value.Any(character => character < 32))
            {
                throw new ComponentFeatureWriteException(key + " is invalid.");
            }
            return value;
        }

        private static string ReadOptionalText(JObject source, string key, int maximum)
        {
            var token = source[key];
            if (token == null || token.Type != JTokenType.String)
            {
                throw new ComponentFeatureWriteException(key + " must be text.");
            }
            var value = token.Value<string>()?.Trim() ?? string.Empty;
            if (value.Length > maximum || value.Any(character => character < 32))
            {
                throw new ComponentFeatureWriteException(key + " is invalid.");
            }
            return value;
        }

        private static bool ReadStrictBoolean(JObject source, string key)
        {
            var token = source[key];
            if (token == null || token.Type != JTokenType.Boolean)
            {
                throw new ComponentFeatureWriteException(key + " must be a boolean.");
            }
            return token.Value<bool>();
        }

        private static int ReadStrictInteger(JObject source, string key)
        {
            var token = source[key];
            if (token == null || token.Type != JTokenType.Integer)
            {
                throw new ComponentFeatureWriteException(key + " must be an integer.");
            }
            var value = token.Value<long>();
            if (value < int.MinValue || value > int.MaxValue)
            {
                throw new ComponentFeatureWriteException(key + " is out of range.");
            }
            return (int)value;
        }

        private static List<string> ReadUniquePathArray(
            JObject source,
            string key,
            int minimum,
            int maximum)
        {
            var array = source[key] as JArray
                ?? throw new ComponentFeatureWriteException(key + " must be an array.");
            if (array.Count < minimum || array.Count > maximum)
            {
                throw new ComponentFeatureWriteException(key + " exceeds its fixed bound.");
            }
            var values = array.Select(item =>
            {
                if (item.Type != JTokenType.String)
                {
                    throw new ComponentFeatureWriteException(key + " entries must be text.");
                }
                return NormalizeHierarchyPath(item.Value<string>() ?? string.Empty, key);
            }).ToList();
            if (values.Distinct(StringComparer.Ordinal).Count() != values.Count)
            {
                throw new ComponentFeatureWriteException(key + " entries must be unique.");
            }
            return values;
        }

        private static string NormalizeScenePath(string value)
        {
            return ComponentFeatureWriteCore.NormalizeScenePath(value);
        }

        private static string NormalizeHierarchyPath(string value, string label)
        {
            var normalized = (value ?? string.Empty).Trim();
            var parts = normalized.Split('/');
            if (normalized.Length == 0
                || normalized.Length > 2048
                || normalized.IndexOf('\\') >= 0
                || normalized.StartsWith("/", StringComparison.Ordinal)
                || normalized.EndsWith("/", StringComparison.Ordinal)
                || parts.Any(part => string.IsNullOrWhiteSpace(part) || part == "." || part == ".."))
            {
                throw new ComponentFeatureWriteException(label + " path is invalid.");
            }
            return normalized;
        }
    }
}
